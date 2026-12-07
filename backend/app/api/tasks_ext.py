"""P2: 任务写操作鉴权 + done/note 专用端点 + activity 查询。

token 模型（§7.2：写入需 X-Tridea-Token；只读可免 token）：
- 服务端未配置 TRIDEA_TOKEN 环境变量 → 开放模式（本地单机 UI 场景，写放行）；
- 配置了 → 所有写操作必须带 X-Tridea-Token 且匹配，否则 401。
CLI 同规则：agent.json 有 token 就带，没有就不带（服务端决定松紧）。

done 语义（§7.3 + §5.3.6）：完成必须带 note（agent 留证据、人留理由），
空 note 拒绝 422 —— 这是「账本纪律」，不是体验优化。
"""

import re
import json
import logging
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Mapping, Optional

from fastapi import APIRouter, Depends, Header, HTTPException, Query, Request
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased

from app.config import settings
from app.constants import (
    ACTOR_ALLOWLIST_EMPTY_REASON,
    ACTOR_ALLOWLIST_ENV,
    ACTOR_BINDING_MODE_DEFAULT,
    ACTOR_BINDING_MODE_ENV,
    ACTOR_BINDING_MODES,
    MISSING_ACTOR_POLICY,
    TOKEN_ACTOR_ENV,
    UNATTRIBUTED_ACTOR,
    AUTHORIZED_ACTIONS,
    CHECK_METHODS,
    PAGE_SIZE_MAX,
    POLICY_VERSION,
    SETTLEMENT_POLICY,
    TASK_STATUS_TERMINAL,
    TASK_STATUSES,
)
from app.database import get_db
from app.models.activity import ActivityLog
from app.models.task import Task
from app.models.task_step import TaskStep
# 前缀约定的**唯一真源**是叶子模块，本文件只**转出**它 ——
# 从前这里另写一份字面量，两边漏改就是"CLI 分组整条不显示"那类静默不一致。
from app.api.query_guard import reject_unknown_query
from app.services.evidence_prefixes import EVIDENCE_PREFIXES  # noqa: F401  (对外转出)
from app.schemas.insight import is_valid_actor
from app.schemas.task import (
    StepCreateBody,
    StepCreateResponse,
    StepResponse,
    StepStatusUpdate,
    StepSummary,
    STEP_FINAL_STATUSES,
    STEP_STATE_MACHINE,
    STEP_VALID_STATUSES,
    TaskResponse,
)
from app.services.activity import record_activity
# 敏感隔离阶段 2：activity / 排期 / 步骤 / 接手包的只读过滤。
from app.sensitivity import (
    WRITE_FORBIDDEN_DETAIL,
    hidden_from_request,
    is_privileged_request,
    require_write_visible,
    visible_activity_clause,
    visible_child_clause,
    visible_note_ids,
)
from app.services.lineage import record_lineage
from app.services.note_lifecycle import (
    extract_note_refs,
    extract_task_note_refs,
    settle_note_consumption,
)
from app.services.scheduling import topo_order_tasks

logger = logging.getLogger("tridea.tasks_ext")

activity_router = APIRouter(prefix="/api/activity", tags=["activity"])


def _expected_token() -> str | None:
    """TRIDEA_TOKEN 优先环境变量，回落 Settings 字段（测试注入用）。"""
    import os

    return os.environ.get("TRIDEA_TOKEN") or getattr(settings, "TRIDEA_TOKEN", None) or None


# ---------------------------------------------------------------------------
# **actor 绑定令牌** —— env 契约 + 三模式
#
# 令牌鉴权不自动验证调用方自报的 `by`。绑定配置通过白名单和 off/warn/enforce
# 三模式显式约束声明；配置边界见 `app/constants.py` 的 ACTOR_BINDING_MODE_ENV。
#
# 本节的**判据单一来源**都在这里：常量来自 constants，解析/校验/检查都在本文件。
# 所有挂载 `require_write_token` 的写端点共享同一套判据。
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class ActorBindingConfig:
    """生效的绑定配置（**不可变**：解析一次，运行期不重算）。"""

    mode: str
    allowlist: tuple[str, ...]
    token_actor: Optional[str]

    @property
    def enabled(self) -> bool:
        """是否需要做一致性检查（off ⇒ 完全不做任何事）。"""
        return self.mode != "off"

    @property
    def enforced(self) -> bool:
        """是否**真的在拦**（enforce **且**本进程有写令牌，见 `ineffective_reason`）。

        ⚠️ **不能只看 mode**（复核反例 4）：`mode=enforce` 但**未配 `TRIDEA_TOKEN`** 时，
        开放模式分支在 `require_write_token` 里**先 return 了**，本层根本不会跑 ⇒
        没有任何东西被拦。此时若 policy 报 `enforced: true`，就是**契约说谎**：
        读者会据此以为冒名已被挡住。

        这个属性只用于**对外汇报**；实际拦截判据仍是 `evaluate_actor_binding` 的返回值
        （那里的 mode 判断不受影响 —— enforce 配置该拒的仍然按配置拒，
        只是开放模式下这段代码压根不会被走到）。
        """
        return self.mode == "enforce" and bool(_expected_token())

    @property
    def ineffective_reason(self) -> str:
        """`enforce` 却没在拦时的**原因**（空串 = 正常生效）。

        机读：让 `policy` 的读者能区分「闸门关着」和「闸门开了但没通电」。
        """
        if self.mode != "enforce":
            return ""
        if not _expected_token():
            return (
                "TRIDEA_TOKEN 未配置 ⇒ 服务处于**开放模式**，"
                "require_write_token 在鉴权分支就直接放行，一致性检查根本不会执行 ⇒ "
                "enforce 实际不生效。要它生效必须同时配 TRIDEA_TOKEN。"
            )
        return ""


def _actor_is_valid(value: str) -> bool:
    """复用 `schemas.insight.is_valid_actor`（**不另立判据**，见该函数的 E86 注释）。"""
    return is_valid_actor(value)


def parse_actor_binding(environ: Mapping[str, str] | None = None) -> ActorBindingConfig:
    """解析三个 env → `ActorBindingConfig`。**非法值一律 ValueError（响亮失败）**。

    `environ` 可注入（测试/自检用），缺省读 `os.environ`。**纯函数**（不缓存、不读全局），
    缓存由模块级 `current_actor_binding()` 负责 —— 这样测试可以在同进程里反复解析不同组合。

    ## 非法值清单（每条都对应一个可失败的测试）

    | 配置 | 处置 |
    |---|---|
    | `MODE` 不在 `{off, warn, enforce}` | `ValueError`（带**允许值全集**与**实际值**） |
    | `MODE != off` 且白名单为空/缺失 | `ValueError`（"白名单为空等于拒绝所有写"） |
    | 白名单条目为空（连续逗号 / 尾随逗号） | `ValueError` |
    | 白名单条目不是合法 actor（`is_valid_actor` 判） | `ValueError`（点名是哪一个） |
    | `TRIDEA_TOKEN_ACTOR` 不是合法 actor | `ValueError` |

    ⚠️ **`MODE=off` 时不要求白名单**：本段刻意不碰开放模式（未配 `TRIDEA_TOKEN` 时一切照旧），
    而"先写好白名单、稍后再开模式"是正常运维序 —— 在 off 下逼着配齐只会让人把 mode 也一起改坏。
    """
    import os

    env = os.environ if environ is None else environ

    raw_mode = (env.get(ACTOR_BINDING_MODE_ENV) or "").strip()
    mode = raw_mode or ACTOR_BINDING_MODE_DEFAULT
    if mode not in ACTOR_BINDING_MODES:
        raise ValueError(
            f"环境变量 {ACTOR_BINDING_MODE_ENV}={raw_mode!r} 非法：只接受 "
            f"{list(ACTOR_BINDING_MODES)}（大小写敏感）。**拒绝启动** —— "
            "静默回落会让你以为闸门开了、其实没开（T-8 同一条教训）。"
        )

    # 白名单：逗号分隔；**不做"静默过滤空串"**（多打一个逗号是配置错误，不是空条目）
    raw_allow = env.get(ACTOR_ALLOWLIST_ENV)
    if raw_allow is None or raw_allow.strip() == "":
        allowlist: tuple[str, ...] = ()      # 未配置 / 显式空 / 纯空白 = 空白名单（下面按 mode 判）
    else:
        entries = [p.strip() for p in raw_allow.split(",")]
        for i, item in enumerate(entries):
            if not item:
                raise ValueError(
                    f"环境变量 {ACTOR_ALLOWLIST_ENV}={raw_allow!r} 里有**空条目**"
                    f"（第 {i + 1} 段）—— 连续逗号 / 尾随逗号都是配置错误。"
                    f"合法形态：逗号分隔的 actor 名，如 "
                    f"'agent:lead,agent:dsh-a-lead,human'。**拒绝启动**"
                    f"（静默跳过空条目会掩盖配置里真实存在的错）。"
                )
        for item in entries:
            if not _actor_is_valid(item):
                raise ValueError(
                    f"环境变量 {ACTOR_ALLOWLIST_ENV} 的条目 {item!r} 不是合法 actor："
                    f"只允许 'human' 或 'agent:<name>'（<name> 限 [A-Za-z0-9._:-]{{1,64}}）。"
                    f"**拒绝启动** —— 非法条目永远匹配不上，等于白名单少一人而你不知道。"
                )
        allowlist = tuple(entries)

    if mode != "off" and not allowlist:
        raise ValueError(
            f"环境变量 {ACTOR_BINDING_MODE_ENV}={mode!r} 但 {ACTOR_ALLOWLIST_ENV} 为空/未配置。"
            f"{ACTOR_ALLOWLIST_EMPTY_REASON}。**拒绝启动**"
        )

    raw_token_actor = (env.get(TOKEN_ACTOR_ENV) or "").strip()
    token_actor = raw_token_actor or None
    if token_actor is not None and not _actor_is_valid(token_actor):
        raise ValueError(
            f"环境变量 {TOKEN_ACTOR_ENV}={raw_token_actor!r} 不是合法 actor："
            f"只允许 'human' 或 'agent:<name>'。**拒绝启动** —— "
            f"它是要和请求里的 `by` 逐字比对的值，写错会让每一次写都被判不符。"
        )

    return ActorBindingConfig(mode=mode, allowlist=allowlist, token_actor=token_actor)


_actorbinding_cache: Optional[ActorBindingConfig] = None


def current_actor_binding() -> ActorBindingConfig:
    """模块级缓存（**启动期解析一次**，与 TRIDEA_TOKEN 同样是"改配置要重启"）。

    不缓存的代价：每个写请求都解析三个 env + 逐条正则校验 —— 有成本且**掩盖**"改了 env 却没重启"
    这一事实（读者会以为热生效）。缓存住 = 与方案 A 的令牌行为同一条运维语义。
    测试要换配置：设 env 后 `reset_actor_binding_cache()`（或直接调 `parse_actor_binding(...)`）。
    """
    global _actorbinding_cache
    if _actorbinding_cache is None:
        _actorbinding_cache = parse_actor_binding()
    return _actorbinding_cache


def reset_actor_binding_cache() -> None:
    """清缓存（**只给测试与自检用**；生产没有调用点，含"换配置热生效"的场景）。"""
    global _actorbinding_cache
    _actorbinding_cache = None


#: 冒名/未登记时的错误码标识（机读；`detail` 是对象，既有的字符串 detail 判据不受影响）
ACTOR_MISMATCH_ERROR = "actor_mismatch"


def evaluate_actor_binding(by, cfg: ActorBindingConfig | None = None, *, field: str = "by") -> Optional[dict]:
    """判 `by` 与配置是否一致。返回**不符原因**（dict）或 `None`（相符 / 无需判定）。

    `by` 为 `None` / 空白 = **请求没有声明身份** ⇒ 本层**不判**（返回 None）。
    为什么（已知边界，**如实登记**）：本层的职责是"你**声称**的身份和你**拿的令牌**对不对得上"；
    没声称就没有可校验的声明。这条边界有真实代价，见 `enforce_actor_binding` 的 docstring。

    判据两条（都可单独命中，`reasons` 全列出来便于一次改完）：
      ① `by` 不在白名单（**未登记的身份**）；
      ② 配了 `TRIDEA_TOKEN_ACTOR` 且 `by != token_actor`（**令牌属于别人**）。
    """
    if not isinstance(by, str) or not by.strip():
        return None
    cfg = cfg or current_actor_binding()
    by = by.strip()

    reasons: list[str] = []
    if by not in cfg.allowlist:
        reasons.append("by_not_in_allowlist")
    if cfg.token_actor is not None and by != cfg.token_actor:
        reasons.append("by_mismatch_token_actor")
    if not reasons:
        return None

    detail: dict = {
        "error": ACTOR_MISMATCH_ERROR,
        "by": by,
        "mode": cfg.mode,
        "reasons": reasons,
        "message": _actor_mismatch_message(by, cfg, reasons, field=field),
    }
    if cfg.token_actor is not None:
        detail["token_actor"] = cfg.token_actor
    return detail


def _actor_mismatch_message(by: str, cfg: ActorBindingConfig, reasons: list[str], *, field: str) -> str:
    """错误/日志文案（人读）：**点名"你的令牌属于谁、你声称的是谁、怎么改"**。"""
    parts: list[str] = []
    if "by_not_in_allowlist" in reasons:
        parts.append(f"你声称的 {by!r} 不在 actor 白名单里（未登记的身份）")
    if "by_mismatch_token_actor" in reasons:
        parts.append(f"你的令牌属于 {cfg.token_actor!r}，但你声称 {by!r}")
    fix = (
        f"修法：把 `{field}` 改成你令牌对应的 actor"
        + (f"（{cfg.token_actor!r}）" if cfg.token_actor else "")
        + "；若这个身份确实该被允许，由运维把它加进 "
        + ACTOR_ALLOWLIST_ENV + " 并重启。"
    )
    return "；".join(parts) + "。" + fix


async def _declared_body_actor(request: Optional[Request]) -> Optional[str]:
    """从**原始请求体**取 `by`（鉴权层可用；不依赖各端点的 body 模型）。

    为什么读原始 body 而不是给各端点加一个 `body.by` 参数：
      · 各端点的 body 模型不同（pydantic 模型 / 裸 `dict` / 无 body）：`files.py` 多数是
        `body: dict`，`delete_scan_root` 压根没有 body —— 让每个端点自己转述，必然漏一处；
      · 本层要的是"请求**声称**了什么"，与各端点怎么解析成模型无关；
      · `Request.body()` 是**缓存**的（starlette 读过就存进 `_body`）⇒ 端点随后正常解析
        body 不会二次读 socket（实测：同一请求内 body 只从流里读一次）。
    """
    if request is None:
        return None
    try:
        raw = await request.body()
    except Exception:                                  # noqa: BLE001 —— 读不到就"没声明"
        return None
    if not raw:
        return None
    try:
        parsed = json.loads(raw)
    except (ValueError, UnicodeDecodeError):
        return None                                    # 非 JSON body（如 DELETE 无体）⇒ 无声明
    if not isinstance(parsed, dict):
        return None
    by = parsed.get("by")
    return by if isinstance(by, str) else None


async def enforce_actor_binding(request: Optional[Request] = None) -> None:
    """**actor↔token 一致性检查**（方案 B 第一段的核心判据）。挂在写鉴权链上。

    ## 三模式语义（`TRIDEA_ACTOR_BINDING_MODE`）

    | mode | 行为 |
    |---|---|
    | `off`（默认） | **完全不做任何事**：不读 body、不打日志 ⇒ 写行为与改前逐字相同 |
    | `warn` | 检查；不符 ⇒ **warning 日志**（含 by / token_actor / 原因）后**放行**。观察期 |
    | `enforce` | 检查；不符 ⇒ **422 `actor_mismatch`**（detail 是对象，含 by / token_actor / reasons / message） |

    ## 什么算不符
      · `by` 不在 `TRIDEA_ACTOR_ALLOWLIST`（未登记的身份）；
      · 配了 `TRIDEA_TOKEN_ACTOR` 且 `by != token_actor`（令牌属于 X 却声称 Y）。

    ## 已知边界（公开契约见 `policy.binding.known_gap`）

    本依赖的自动 body 检查只读取 `by`。项目写端点在鉴权通过后另行检查实际使用的 `X-Actor`；
    不会在全局扫描其它身份字段。
    文件处置写入在缺少 `by` 时使用本依赖返回的绑定身份（若有）；开放模式和 off 保持 human。

    另一个边界：**未配 `TRIDEA_TOKEN` 的开放模式不做检查**（本段不碰开放模式；
    而且开放模式下 `require_write_token` 也拿不到任何令牌身份，检查没有意义）——
    ⚠️ 所以 `mode=enforce` + 无 `TRIDEA_TOKEN` 时**闸门没通电**，`config.enforced` 为 False、
    `ineffective_reason` 会写明原因（复核反例 4：契约不许谎报 enforced）。
    """
    if not current_actor_binding().enabled:
        return                                          # off：不读 body、不打日志（零变化）
    check_declared_write_actor(await _declared_body_actor(request))


def check_declared_write_actor(actor: Optional[str], *, field: str = "by") -> None:
    """在写令牌验证通过后检查端点使用的声明；开放模式和 off 不做绑定校验。"""
    if not _expected_token():
        return
    cfg = current_actor_binding()
    if not cfg.enabled:
        return
    mismatch = evaluate_actor_binding(actor, cfg, field=field)
    if mismatch is None:
        return
    if cfg.enforced:
        raise HTTPException(status_code=422, detail=mismatch)
    logger.warning(
        "[tridea] actor 绑定不符（mode=%s，**放行**）：%s=%r token_actor=%r 原因=%s —— %s",
        cfg.mode, field, mismatch["by"], cfg.token_actor, mismatch["reasons"], mismatch["message"],
    )


async def require_write_token(
    request: Request = None,
    x_tridea_token: Optional[str] = Header(default=None, alias="X-Tridea-Token"),
) -> str:
    """写操作鉴权依赖：**鉴权 + （可选）actor 绑定校验**，返回本次写操作的 actor。

    ## 返回值的三种形态（**`TOKEN_ACTOR` 受 mode 约束**，见下）

    - 未配 `TRIDEA_TOKEN` ⇒ 开放模式，直接放行，返回 `human`（**不检查白名单**：本段不碰开放模式）；
    - 配了、校验失败 ⇒ **401**（不变）；
    - 配了、校验通过 ⇒：
        · `TRIDEA_ACTOR_BINDING_MODE != off` **且**配了 `TRIDEA_TOKEN_ACTOR` ⇒ **返回该 actor**；
        · 否则（含 `mode=off`，或没配 `TOKEN_ACTOR`）⇒ **仍返回 `human`**。

    ### ⚠️ 为什么 `TOKEN_ACTOR` 必须受 mode 约束

    修前这里是「只要配了 `TOKEN_ACTOR` 就返回真身份，**与 mode 无关**」⇒ `mode=off` 时账本
    从 `unattributed` 变成 `agent:probe`（复核员实测 done/note/projects 三处）——
    **与本函数"off ⇒ 逐字相同"的承诺自相矛盾**。两种出路：
      · **A（本实现）**：`TOKEN_ACTOR` 也受 mode 约束 ⇒ 三模式语义自洽：**off = 完全旧行为**；
      · B：让它与 mode 无关，但那就必须把措辞改成「off 只关掉一致性检查，账本仍会变」。
    选 A 的理由：`off` 是**绝大多数部署的默认值**，也是出问题时的一行回滚位（删 env 即还原）；
    默认值必须是"什么都没变"才配得上"回滚位"这个身份。B 会让"回滚"回不干净。

    ## 为什么在这里挂 `enforce_actor_binding`

    所有声明 `Depends(require_write_token)` 的写端点共用这一入口。
    一致性检查集中在这里，各端点可以继续使用原有请求体。
    它在**鉴权通过之后、业务逻辑之前**跑 ⇒ `off` 模式下连 body 都不读，行为逐字不变。

    ⚠️ **本函数不改 `_resolve_write_actor` 的语义**：显式 `by` 仍然优先；一致性检查是
    **独立的一层**（声明对不对得上令牌），不是"用令牌身份覆盖 by"。
    """
    expected = _expected_token()
    if expected is None:
        # 开放模式：未配置 token，本地单机场景写放行（**不做绑定检查**，见上面边界）
        return "human"
    if not x_tridea_token or x_tridea_token != expected:
        raise HTTPException(status_code=401, detail="Missing or invalid X-Tridea-Token")
    # 令牌已通过 ⇒ 本段新增的一致性检查（off 模式在此直接 return，零开销）
    await enforce_actor_binding(request)
    cfg = current_actor_binding()
    # ⚠️ **`TOKEN_ACTOR` 受 mode 约束**（复核反例 1）：off ⇒ 不返回真身份，保持"完全旧行为"。
    #    off 是默认值、也是回滚位（删 env 即还原）—— 它必须是"什么都没变"才配得上这个身份。
    if cfg.mode == "off":
        return "human"
    return cfg.token_actor or "human"


class TaskDoneRequest:
    """done 请求体（用普通类避免与 pydantic 校验冲突的场景不需要 —— 见下方 pydantic）"""

    pass


from pydantic import BaseModel  # noqa: E402


class TaskDoneBody(BaseModel):
    note: str
    by: str = "human"  # human | agent:<name>
    expect_status: Optional[str] = None  # §5.3.6 CAS：agent 完成时校验当前状态

    # T-54：完成凭据（二次检测）。**只允许经 done 落库** —— TaskUpdate 显式拒绝这三键。
    # 复核者（human | agent:<name>，非法 → 422）
    checked_by: Optional[str] = None
    # 复核方法（∈ CHECK_METHODS，非空且不在白名单 → 422）
    check_method: Optional[str] = None
    # 复核证据（并入 task.evidence，**沿用既有前缀约定** note:/doc:/commit:/file:，
    # 不新增第四套语法；无前缀按 other 原样展示）
    check_evidence: Optional[list[str]] = None

    # 未知字段必须拒绝（pydantic 默认 extra=ignore 会静默丢弃 done_by 这类别名，
    # 「我传了却没生效」的无声失败）—— 错传字段名 → 422 响亮失败
    model_config = {"str_strip_whitespace": True, "extra": "forbid"}


class TaskNoteBody(BaseModel):
    note: str
    by: str = "human"

    # 未知字段必须拒绝（pydantic 默认 extra=ignore 会静默丢弃 done_by 这类别名，
    # 「我传了却没生效」的无声失败）—— 错传字段名 → 422 响亮失败
    model_config = {"str_strip_whitespace": True, "extra": "forbid"}


class TaskReviewBody(BaseModel):
    """WS-E 复核请求体 —— **「待复核」列表的唯一合法减项入口**。

    ## 为什么需要独立的复核入口

    已完成但缺复核凭据的卡不能仅靠重复 done 或 PATCH 补齐凭据：

    - `POST /api/tasks/{id}/done` 对 `status=done` 的卡走 `duplicate_complete` 分支
      （`done_task` 里 `if task.status == "done":` 的 `duplicate_complete` 分支）—— 只记 activity，**不落** `checked_by/check_method`；
      它刻意不落（重复 done 不改变任何事实，不该变成新的报错源）。
    - `PATCH /api/tasks/{id}` 显式拒绝这三键（`schemas/task.py` 的
      `_reject_completion_check_fields`）—— 防的就是"绕过 done 闸门写凭据"。
    因此需要 review 入口补写事后复核凭据，使待复核卡能在独立复核后离开队列。

    ## 本端点与 done 的分工（硬约束：不改 done 的既有语义）

    | | `done` | `review`（本端点） |
    |---|---|---|
    | 状态要求 | 非 done（done 走 duplicate_complete） | **必须 done**，否则 409 |
    | 写什么 | status/completed_at/done_by + 凭据 | **只写凭据三列** + evidence |
    | 触发时机 | 卡做完的那一刻 | 事后第三方真复核过的那一刻 |
    | `by` 语义 | 结算者（`done_by`） | 留痕 actor（**可与复核者是同一人**；见下） |

    ⚠️ **`by` 与 `checked_by` 刻意是两个字段**：
      · `by` = 谁在调这个端点（留痕 actor，与全仓写端点同口径）；
      · `checked_by` = **真正做复核的人**（落 `tasks.checked_by`，卡面据此判同源）。
    合成一个会让"agent 代跑、人做复核"这种最常见形态无法表达。

    ## 复核者判据（复用，不另写一套）

    **必须复用** `_implementer_of_record` / `_creator_of_record`（本文件既有函数，
    `done` 的硬闸与卡面 `_attach_review_state` 用的就是它们）——
    本仓有「同一事实三套判据」的前科（见 `done` 内 CR-1 注释），**不许**在这里
    新写一套"谁实现的"判断。

    与 `done` 的 `_validate_second_check` 的差别：那条是**默认关**的硬闸；
    本端点**无条件**执行同源校验（进这个端点就是为了落"独立复核"，自证进来毫无意义），
    且错误码用 **422**（形态/判据错误，非状态冲突 —— 409 专留给状态不匹配）。
    """

    # 复核意见（必填，非空）—— 与 done 的 note 同纪律：复核不留话等于没复核。
    note: str
    # 复核者（human | agent:<name>，非法 → 422）。**必填**：这个端点就是为落它而存在。
    checked_by: str
    # 复核方法（∈ CHECK_METHODS，非空且不在白名单 → 422）
    check_method: str
    # 复核证据（并入 task.evidence，**沿用既有前缀约定** note:/doc:/commit:/file:，
    # 不新增第四套语法；无前缀按 other 原样展示）
    check_evidence: Optional[list[str]] = None
    # 调用者身份（human | agent:<name>）—— 与全仓写端点同口径，缺省 human。
    by: str = "human"

    # 未知字段必须拒绝（pydantic 默认 extra=ignore 会静默丢弃别名，
    # 「我传了却没生效」的无声失败）—— 错传字段名 → 422 响亮失败
    model_config = {"str_strip_whitespace": True, "extra": "forbid"}


def _is_real_identity(actor) -> bool:
    """token 侧给的 actor 是不是**真身份**（`agent:<name>`）。

    `require_write_token` 返回 `TRIDEA_TOKEN_ACTOR=agent:<name>` 所声明的身份时，
    这里返回 True，下游 `_resolve_write_actor` 的 `unattributed_when_missing` 分支
    与 `projects._audit_actor` 可据此区分令牌身份和缺失声明。
    返回 `human` 或未解析的依赖对象时为 False。
    """
    return isinstance(actor, str) and actor.strip().startswith("agent:")


def _missing_actor_value(endpoint: str) -> str:
    """**没拿到身份**时怎么办。

    - 默认（`MISSING_ACTOR_POLICY = "unattributed"`）：返回 `unattributed` ——
      **绝不冒充 human**，且该值在库里**一眼可查**（`grep unattributed`）；
    - 策略切成 `"reject"`（①）：直接 422（与 claim 的硬要求同范式）。
      默认不选它的原因写在 constants 的注释里（会打破未配置 operator 的前端 / 不带 --by 的 CLI 与脚本）。
    """
    if MISSING_ACTOR_POLICY == "reject":
        raise HTTPException(
            status_code=422,
            detail=(
                "写操作必须带身份：body 传 "
                + "by"
                + "（human | agent:<name>）—— 服务端不再把'没给身份'静默记成 human"
                "（端点 " + endpoint + "）"
            ),
        )
    return UNATTRIBUTED_ACTOR


def _actor_or_fallback(actor, fallback: str = "human") -> str:
    """FastAPI 正常解析 Depends 返回真实 actor；测试直调 API 函数时
    传入的是未解析的 Depends 对象（fastapi.params.Depends 实例）——
    回落 fallback，绝不把非 str 写进 DB。"""
    from fastapi.params import Depends as DependsParam

    if isinstance(actor, DependsParam) or not isinstance(actor, str):
        return fallback
    return actor or fallback


def _validate_actor(by: str, *, field: str = "actor") -> str:
    """任务侧 actor 校验（**长度上界 / 控制字符**这一层）。

    ⚠️ **本函数与 `is_valid_actor` 分工不同，别合并**：
      · 本函数：`len > 100`（**整串 by** 的上界，历史口径）+ 控制字符；判据与字段名无关；
      · `is_valid_actor`：`agent:` **之后那段**的字符集与长度（`[A-Za-z0-9._:-]{1,64}`），
        与建议/纸条/CLI 侧同一判据。
    两者量纲不同（整串 vs 段）⇒ 不是同一个数字写错两遍。合并会让 `env:<machine>` 这类
    合法形态跟着被 64 卡住。

    `field` 只用于**错误文案**：调用方（如 `checked_by`）希望错误里出现**它自己的字段名**，
    否则用户看到"invalid actor name"不知道该改哪个键（修前 `checked_by` 路径靠
    `is_valid_actor` 的那句文案兜住，E86 一度把顺序改了导致该文案丢失 —— 已还原为
    "先长度、后白名单"的既有顺序）。
    """
    by = (by or "").strip() or "human"
    if len(by) > 100 or any(c in by for c in "\r\n\x00"):
        raise HTTPException(status_code=422, detail=f"invalid {field} name")
    return by


# ---------------------------------------------------------------------------
# **写操作身份**——信号判定 + actor 解析（本文件是唯一权威实现）
#
# 判定规则（`tasks.py` 复用同一套规则）：
#   写端点 ∧ 请求体**没有显式 `by`**（Pydantic `model_fields_set`：能区分"传了 by=human"
#   与"压根没传"） ∧ 请求**不是浏览器 UI**（`X-Tridea-Client: ui` 或浏览器 UA）
#   ⇒ 每进程**恰一次** warning（文本带修法、**不阻断**）。
# 反例与保守方向见 `tasks.py` 的同名注释（UI 不刷屏；curl/脚本会报；伪装 UA 会漏）。
#
# `_resolve_write_actor`：显式 `by` > 写鉴权依赖给出的 actor > `human`。
#   · `require_write_token` 在绑定配置允许时返回 TRIDEA_TOKEN_ACTOR 声明的身份；
#     mode=off 或未配该身份时仍返回 human，具体条件以鉴权依赖为准。
#   · done/note/review/steps/step-status 与 spec_ingest/projects 的同类兜底
#     消费同一令牌身份，缺少显式声明不必然表示没有身份。
#   · 显式 `by` 仍然优先且要过 `_validate_actor`（用户输入，保留原有 422 校验）；
#     兜底值由服务端给出、不是用户输入，不再重复校验。
# ---------------------------------------------------------------------------

_IDENTITY_MISSING_WARNING = (
    "[tridea] 写操作未携带操作者身份（body 里没有 `by`）⇒ activity 记成 `unattributed`"
    "（**不再冒充 human**）。修法：agent/脚本侧带上 `by`"
    "（CLI: `--by agent:<name>`；HTTP: 请求体 `{\"by\": \"agent:<name>\"}`）。本行每进程只打印一次。"
    "⚠️ 若配了 TRIDEA_TOKEN_ACTOR，缺 by 会记**该令牌身份**而不是 unattributed"
    "（此时「没自报」不等于「没身份」，信号也就不发）。"
)

_identity_missing_warned = False


def _resolve_creation_source(data, client_is_ui) -> str:
    """**创建类写操作**的身份语义（与 `_resolve_write_actor` 同族）。

    ## 为什么需要它

    **写操作**（PATCH / done / note / steps）的缺身份口径为 `unattributed`，
    但**建卡**这条路没动 —— 它的身份通道是 `source`（不是 `by`），而 `source` 的 schema 缺省是
    `"manual"`、CLI 缺省恒发 `"human"`。于是 `POST /api/tasks` 不带身份时，库里落的是
    `source="manual"`（或 "human"），`activity.actor` 又由 `actor = source if source.startswith("agent:")
    else _actor_or_fallback(actor)` 决定、而 `actor` 今天恒为 `"human"` ⇒ **actor 记 human**。
    「谁建的这张卡」这一层在**创建路径上不可信**，而 P1 刚把"立项+挂卡"变成常用路径 ⇒ 高频触发。

    ## 判定顺序（三条，都是可观察到的事实，不是猜测）

    ① **调用方显式给了 `source`** ⇒ **原样采信**：
       `agent:<name>` 是身份，照用；`note:<id>` / `spec:<id>` / `insight:<id>` / `manual`
       等是**来源类型**（provenance，回答"这张卡从哪来"），同样照用、**绝不降级**。
       ⇒ "从纸条提升为卡"这类调用**一字不变**。
    ② **没给 + 请求来自浏览器 UI**（`X-Tridea-Client: ui` 或浏览器 UA）⇒ 记 `"manual"`。
       ⚠️ **这条判据把 Electron 挂件也算作 UI**（实测挂件默认 UA 含 `Mozilla/` + `Chrome/`，
       命中 `_is_browser_ua`）⇒ 从挂件快速建卡落 `manual`/`human`，而 CLI 不带 `--by` 落
       `unattributed`。**同一动作两条路径口径不一致**。
       此处**只如实写明、不改行为** —— 改它属于身份语义变更，要老板拍板
       （"挂件是人操作的界面" vs "挂件是程序化入口"）。
       这是卡面**既有**的取值（`SourceChip` / `sourceLabel` 对它渲染"人工创建"，且不显示角标）
       ⇒ 卡面与改动前**逐像素相同**；而"UI 只能由人在键盘前操作"是**观察到的事实**，
       记 human 不算冒充（正是本卡验收标准 ② 要保留的那条）。
    ③ **没给 + 非 UI**（CLI / 裸 HTTP / 脚本）⇒ 记 **`unattributed`**（或按
       `MISSING_ACTOR_POLICY="reject"` 直接 422）—— 与 D 完全同源、同样**绝不冒充 human**。

    ## 边界（如实说明）

    · 只覆盖 `POST /api/tasks`。**建议采纳建卡**（`POST /api/insights/{id}/adopt`）走另一条路
      （`Task(...)` 直构，`source=insight:<id>`，actor 取 `insight.writer`）—— provenance 本来就完整，**未改**。
    · `source` 的**形态校验**（字符集）仍在 `schemas/task.py::_source_actor_charset`；
      本函数只决定"缺省填什么"，不放松任何既有判据。
    · **真人用 CLI 不带 `--by`** 也会落 `unattributed` —— 这是**刻意**的：与 D 对 PATCH/done/note
      的口径一致（"没自报身份"就是没自报）。要记名请带 `--by agent:<name>`。
    """
    if "source" in getattr(data, "model_fields_set", set()):
        return data.source
    if client_is_ui is True:
        return "manual"
    return _missing_actor_value("POST /api/tasks")



def _is_browser_ua(user_agent: str | None) -> bool:
    """浏览器 UI 的 User-Agent 判据（保守：认不出就当"非浏览器"，宁可多报一条）。"""
    ua = (user_agent or "").strip()
    if not ua.startswith("Mozilla/"):
        return False
    return any(tag in ua for tag in ("Chrome/", "Firefox/", "Safari/", "Edg/"))


def _client_is_ui(request: Request) -> bool:
    """是否浏览器 UI：显式 `X-Tridea-Client: ui` 或浏览器 UA。作为依赖注入 ⇒ 不改端点顺序。"""
    if (request.headers.get("x-tridea-client") or "").strip().lower() == "ui":
        return True
    return _is_browser_ua(request.headers.get("user-agent"))


def _warn_identity_missing(by_present: bool, client_is_ui, endpoint: str, *, log=None) -> None:
    """`by` 未到达 + 非 UI ⇒ 每进程恰一次 warning（**不阻断写入**）。

    `log` 可选：**调用方传自己模块的 logger**，这样"tasks.py 的端点报在 `tridea.tasks` 下、
    `tasks_ext.py` 的端点报在 `tridea.tasks_ext` 下"—— 助手搬来本文件后**日志归属不变**
    （按 logger 名过滤日志的人不受影响）。"每进程恰一次"的标志是**本文件的模块级**，
    两个模块共用 ⇒ 与搬动前"至多一条"的实际效果一致。
    """
    global _identity_missing_warned
    if by_present or client_is_ui is True or _identity_missing_warned:
        return
    _identity_missing_warned = True
    (log or logger).warning("%s（端点 %s）", _IDENTITY_MISSING_WARNING, endpoint)


def _resolve_write_actor(body, actor_from_token, *, fallback: str = "human",
                        validate_explicit: bool = True,
                        unattributed_when_missing: bool = False) -> tuple[str, bool]:
    """解析写操作的 actor。返回 `(actor, by_explicit)`。

    - `by_explicit=True`：请求体显式带了非空 `by` ⇒ 用它（默认再过 `_validate_actor`）；
    - 否则：用写鉴权依赖给的 actor（今天恒为 `human`，见上方说明），最后兜 `human`。

    ⚠️ `validate_explicit=False`（**E85 复核发现后新增**）：给「自带的字段校验器已经覆盖
    同一批规则、但**长度上界不同**」的调用方用 —— 现有的例子是 `SpecIngestBody.by`
    （自带 `field_validator` 查 `agent:` 前缀与 \r\n\x00，**没有 max_length**）。
    那种情况下再走一遍 `_validate_actor` 会**凭空多出** `len>100 → 422` 这个新行为，
    而调用方要的是"把 token 身份接上、行为一字不变"。把开关写在这里，比让调用方
    自己抄一份解析逻辑更好 —— 抄一份就是第二套判据，将来必然漂移。
    """
    explicit = "by" in getattr(body, "model_fields_set", set())
    if explicit:
        raw = getattr(body, "by", None)
        if not validate_explicit:
            return raw, True
        # 长度/控制字符 与 白名单**两道都过**（字符集白名单也必须在此套用，
        # 否则显式 by 能绕过字符集 —— 那正是"两处判据、一处漏用"的老毛病）。
        v = _validate_actor(raw)
        if not is_valid_actor(v):
            raise HTTPException(
                status_code=422,
                detail=(
                    "by must be 'human' or 'agent:<name>'"
                    "（<name> 限 [A-Za-z0-9._:-]{1,64}，引号/分号/空格一律拒绝）"
                ),
            )
        return v, True
    if unattributed_when_missing and not _is_real_identity(actor_from_token):
        # **身份没到达** ⇒ 记 unattributed（或按策略 422），绝不冒充 human
        return _missing_actor_value("write"), False
    return _actor_or_fallback(actor_from_token, fallback), False


def _validate_note_required(note: Optional[str]) -> str:
    if note is None or not note.strip():
        raise HTTPException(status_code=422, detail="note is required for task done")
    return note


def _validate_expect_status(expect_status: Optional[str]) -> None:
    if expect_status is not None and expect_status not in TASK_STATUSES:
        raise HTTPException(
            status_code=422,
            detail=f"expect_status must be one of {TASK_STATUSES}",
        )


# ---------------------------------------------------------------------------
# T-54：完成凭据（二次检测）—— done 的复核字段校验与结算闸门
# ---------------------------------------------------------------------------

def _validate_checked_by(checked_by: Optional[str]) -> Optional[str]:
    """复核者校验：空/空白 = 未提供（软规则路径，不报错）；非空则必须是合法 actor。

    复用本文件既有 actor 助手 `_validate_actor`（长度/控制字符）后再套白名单判据
    `is_valid_actor`（与建议/纸条侧同一判据，human | agent:<name>）。
    """
    if checked_by is None or not checked_by.strip():
        return None
    v = _validate_actor(checked_by)
    if not is_valid_actor(v):
        raise HTTPException(
            status_code=422,
            detail="checked_by must be 'human' or 'agent:<name>'",
        )
    return v


def _validate_check_method(check_method: Optional[str]) -> Optional[str]:
    """复核方法校验：空 = 未提供；非空且不在 CHECK_METHODS → 422（fail-loud，不猜）。"""
    if check_method is None or not check_method.strip():
        return None
    v = check_method.strip()
    if v not in CHECK_METHODS:
        raise HTTPException(
            status_code=422,
            detail=f"check_method must be one of {CHECK_METHODS}",
        )
    return v


def _validate_review_fields(checked_by: str, check_method: str) -> tuple[str, str]:
    """WS-E 复核字段校验（**必填两项**，与 done 的可选语义刻意不同）。

    本端点就是为落「谁复核过、用什么方法」而存在 ⇒ 两项缺一即 422（不是软规则）。

    校验器**全部复用既有实现**（不新写判据）：
      · `_validate_checked_by`（长度/控制字符 + `is_valid_actor` 白名单）；
      · `_validate_check_method`（`CHECK_METHODS` 白名单）。
    复用的价值不只是少写代码：**报错文案、边界值、将来收紧点**都只有一处。
    """
    cb = _validate_checked_by(checked_by)
    if not cb:
        # `_validate_checked_by` 把空值当"未提供"返回 None（done 侧软规则）；
        # 本端点两项都必填 ⇒ 在这里显式 422，**不改**那个函数的既有语义。
        raise HTTPException(
            status_code=422,
            detail="checked_by is required for review（复核者必须实名：human | agent:<name>）",
        )
    cm = _validate_check_method(check_method)
    if not cm:
        raise HTTPException(
            status_code=422,
            detail=(
                "check_method is required for review（复核方法必填，∈ "
                f"{CHECK_METHODS}）"
            ),
        )
    return cb, cm


def _validate_reviewer_independence(
    checked_by: str,
    creator: Optional[str],
    implementer_of_record: Optional[str],
    owner_hint: Optional[str],
    done_by: Optional[str],
) -> None:
    """复核者必须**独立**：不得是实现者、开卡人、归属人或结算者（任一命中即 422）。

    ## 判据来源（**复用，不另写一套**）

    `creator` / `implementer_of_record` 由本文件既有的
    `_creator_of_record` / `_implementer_of_record` 从 **activity 账本**推出
    （`done` 的硬闸 `_validate_second_check` 与卡面 `_attach_review_state` 用的就是它们）。
    `owner_hint` / `done_by` 是 tasks 表上的既有列（done_by = 上一次是谁结算的）。

    ⚠️ **为什么不直接调 `_validate_second_check`**：那条是**默认关**的开关闸
    （`_second_check_required()` 为 False 时直接 return），且它的实现者集合里
    含"回落 owner_hint / prior_done_by"与"空集合时用 by 兜底"等**为 done 场景设计**的分支。
    本端点要的是**无条件**、且锚点集合固定的一组判据 ⇒ 单独一个函数更诚实，
    但它**调用的两个账本函数与 done 完全同一个**（这是"不另写一套"的落点）。

    ## 与卡面判据的关系

    卡面 `review_state` 回答「复核者是否作者方」：三锚点（账本 / owner_hint / 建卡人），
    **不含 done_by**（CR-4/J-1）。本端点回答「这条复核记录是否由本卡结算者自写」：
    四锚点，多一个 done_by。命中 done_by **单独出现**时，端点 422 而卡面仍是 checked
    —— 两个问题不同，文案分别说明，不合并（不能再说"卡面会判 same_source"）。
    比较一律走 `_norm_actor`（大小写/首尾标点不敏感）—— 与本仓所有 actor 比较同谓词。
    """
    cb = _norm_actor(checked_by)

    # 作者方锚点（与卡面 same_source 同一命题）与结算者锚点（本端点额外审计闸）分开判。
    author_hits = sorted({
        x for x in (implementer_of_record, owner_hint, creator)
        if x and _norm_actor(x) == cb
    })
    done_hit = bool(done_by) and _norm_actor(done_by) == cb

    if author_hits:
        raise HTTPException(
            status_code=422,
            detail=(
                f"复核者与作者方同源：checked_by({checked_by}) 命中 {author_hits}"
                "（账本实现者 / 归属人 / 开卡人之一）——"
                "「作者自证」不算独立复核，卡面会判 same_source。"
                "请换一位与本卡的创建/实现都无关的复核者。"
            ),
        )
    if done_hit:
        raise HTTPException(
            status_code=422,
            detail=(
                f"复核者是本卡的结算者（done_by={done_by}）："
                "本端点不允许结算者自写复核记录（审计闸）。"
                "注意：卡面按三锚点判「复核者是否作者方」，这种卡仍可能显示"
                "「已复核（非同源声明·结算者自写）」—— 不是 same_source，两个问题不同。"
                "请换一位与本卡创建/实现/结算都无关的复核者。"
            ),
        )


def _second_check_required() -> bool:
    """结算二次检测开关（默认关）。env TRIDEA_SETTLEMENT_REQUIRE_SECOND_CHECK 优先，
    回落 Settings 字段 —— 与 _expected_token 同法（pydantic-settings 不认 TRIDEA_ 前缀）。"""
    import os

    raw = os.environ.get("TRIDEA_SETTLEMENT_REQUIRE_SECOND_CHECK")
    if raw is not None:
        return raw.strip().lower() in ("1", "true", "yes", "on")
    return bool(getattr(settings, "settlement_require_second_check", False))


async def _implementer_of_record(db: AsyncSession, task_id: str) -> str | None:
    """该卡的**实现者**（从 activity 账本推，**不读可改写的 owner_hint**）。

    ## 为什么要它

    修前 `_validate_second_check` 用 `implementer = owner_hint or by` —— 而 `owner_hint`
    是**任意写者都能 PATCH 的普通列**（无理由要求、无归属校验）。隔离实测：

    ```
    [基线] by=me checked_by=me              -> 422   （闸门在工作）
    [B1]   PATCH owner_hint=agent:ghost      -> 200
    [B1]   然后 by=me checked_by=me          -> 200 | review_state=checked | 「已复核（独立）」
    ```

    **契约自己已经知道这类 bug，只修了一半**：policy 明文写「`tasks.source` 可被 PATCH 改写，
    **不得作为判据**」（「开卡人」那一半已锚到 activity），**但「实现者」那一半用的正是同样可改写的 `owner_hint`**。

    ## 口径

    **最早一次进入 `doing` 的 actor**（`MANAGEMENT.md` 已点名这个口径）。
    取不到 ⇒ `None` ⇒ **调用方回落到旧口径**（`owner_hint or by`）——
    这是刻意的：**存量卡**（activity 早于本改动）不该被误伤。

    ⚠️ **回落路径仍可被 PATCH 绕过** —— 但那只影响"账本查不到的老卡"；
    新卡一律走账本。这个边界如实登记在 P-02 §6。
    """
    row = await db.execute(
        select(ActivityLog.actor)
        .where(ActivityLog.task_id == task_id, ActivityLog.to_status == "doing")
        .order_by(ActivityLog.created_at.asc(), ActivityLog.id.asc())
        .limit(1)
    )
    return row.scalar_one_or_none()

async def _creator_of_record(db: AsyncSession, task_id: str) -> str | None:
    """该卡的**开卡人**，取 activity 首条 create 记录的 actor。

    `policy.settlement.independent_required.rule` 逐字写着：

    > checked_by 必须 != 实现者 **且 != 开卡人**
    > （开卡人 = activity 里 action=create 的首条 actor，**不是** tasks.source，后者可被 PATCH 改写）

    而实现此前**只查了前半句** ⇒ 实测反例（硬档下也放行）：
    A 开卡 → 交给 B 做（owner_hint=B）→ B 结算时 checked_by=**A（开卡人）** ⇒ 200。

    ⚠️ **为什么必须读 activity 而不是 `tasks.source`**：
    `source` 是**可被 PATCH 改写**的字段（实测能改），拿它当"开卡人"等于用一个
    调用方随时能改的值做安全判据 —— policy 特意点名了这一点。
    `activity_log` 的 create 记录是**追加式**的，改不掉。

    取"首条"（`created_at` 最早、id 兜底）而不是"任意一条"：一张卡只该被创建一次，
    但**万一**有重复（历史脏数据/并发），取最早那条才是"谁开的卡"的正确语义。

    查不到（老卡、或 activity 被清理）⇒ 返回 `None` ⇒ **该维度不拦**
    （fail-open 是刻意的：判据缺失不等于"有嫌疑"，不能凭"查不到"就拒人结算）。
    """
    row = await db.execute(
        select(ActivityLog.actor)
        .where(ActivityLog.task_id == task_id, ActivityLog.action == "create")
        .order_by(ActivityLog.created_at.asc(), ActivityLog.id.asc())
        .limit(1)
    )
    return row.scalar_one_or_none()

def _validate_second_check(
    by: str,
    checked_by: Optional[str],
    check_method: Optional[str],
    owner_hint: Optional[str],
    creator: Optional[str] = None,
    implementer_of_record: Optional[str] = None,
    prior_done_by: Optional[str] = None,
) -> None:
    """硬闸（仅在开关打开时生效）：**带凭据的 done / review** 必须由非实现者复核，且复核方法必须给出。

    默认关是硬要求：安全功能默认关闭 —— 打开会拦住存量 agent 的带凭据结算路径。
    **不带凭据的 done 不调用本函数**：那是「完工待复核」，落 unchecked 后进
    「待复核」列，由 review 做独立复核；本闸只约束「复核者直接结算」这一语义。
    """
    if not _second_check_required():
        return
    if not checked_by or not check_method:
        raise HTTPException(
            status_code=422,
            detail=(
                "结算二次检测已开启（TRIDEA_SETTLEMENT_REQUIRE_SECOND_CHECK）："
                "done 必须带 checked_by（非实现者）+ check_method（∈ "
                f"{CHECK_METHODS}）"
            ),
        )
    # actor 比较必须大小写不敏感，判据落在归一化后的值上。
    # `checked_by="agent:Creator"` 与 `"agent:Impl"` 都是合法形态，仍需识别同源。
    # 实现者集合取下面三个非空锚点，任一相等即拒：
    # ① implementer_of_record：activity 账本里最早进入 doing 的 actor；
    # ② owner_hint：归属列，也为缺少账本锚点的旧卡提供依据；
    # ③ prior_done_by：本请求之前的 done_by，保留上一次结算者锚点。
    # 账本 actor 也可能来自自报 source，不能据此保证真实主体独立。
    # by 是本次调用者，不无条件并入实现者集合，否则 by == checked_by 的正常结算会被误拒。
    # owner_hint 可被 PATCH 改写，使用该列仍是已知局限，不构成身份独立保证。
    implementers = {x for x in (implementer_of_record, owner_hint, prior_done_by) if x}
    #
    # ⚠️ 上面三个锚点**可能全空**（卡从未 claim、
    #    `owner_hint` 空、从未结算过）⇒ 集合为空 ⇒ `any()` **恒 False ⇒ 自证被放行**。
    #    实测：`creator=owner, by=impl, checked_by=impl`（无 doing / 无 owner_hint）⇒ **200**；
    #    而 CR-3 之前同一探针 ⇒ 422（那时 `by` 在集合里兜住了）。
    #    ⇒ **CR-3 把 `by` 拿掉，同时拿掉了这条兜底。**
    #
    #    修法：集合为空时 **fail-closed** —— 用 `by`（本次结算者）兜底。
    #    **这不与 CR-3 冲突**：CR-3 的问题是"`by` **无条件**并入"（会让标准形态恒被拒）；
    #    这里只在**没有任何实现者锚点可依据**时才用它 —— 此时"结算者自证"是唯一可判的事实。
    if not implementers:
        implementers = {x for x in (by,) if x}
    if any(_norm_actor(checked_by) == _norm_actor(impl) for impl in implementers):
        raise HTTPException(
            status_code=422,
            detail=(
                f"结算二次检测已开启：checked_by({checked_by}) 与实现者同源"
                "（作者自证不算），需由非实现者用独立方法复核"
            ),
        )
    # **开卡人也不得做复核人**。
    # policy 逐字要求「checked_by != 实现者 **且** != 开卡人」，而实现此前只查了前半句 ——
    # 实测反例（硬档下也放行）：A 开卡 → 交 B 做 → B 结算时 checked_by=A ⇒ 200。
    # 与上一条**分开报错**：调用方需要知道"该换谁"，而不是只知道"被拒"。
    if creator and _norm_actor(checked_by) == _norm_actor(creator):
        raise HTTPException(
            status_code=422,
            detail=(
                f"结算二次检测已开启：checked_by({checked_by}) 与**开卡人**同源"
                "（policy 要求复核者 != 实现者 **且** != 开卡人）。"
                f"开卡人取自 activity 的 create 记录（{creator}），**不是 tasks.source**"
                "（后者可被 PATCH 改写，不得作为判据）。请换一位与本卡无创建/实现关系的复核者。"
            ),
        )


# ---------------------------------------------------------------------------
# L6 轮次记录 / 交接：evidence 前缀约定 + 接手包聚合（本期新增）
# ---------------------------------------------------------------------------
# evidence 的元素是**约定字符串**（不做逐项校验，前缀只影响查看时怎么分组）：
#   note:<id>          引用纸条（既有语义，结算扫描只认这个前缀）
#   doc:<仓内相对路径>  引用长文（taskboard 报告/计划/规范）
#   commit:<hash>      引用提交
#   file:<仓内相对路径> 引用产物文件（截图/构建物）
# 无前缀或未知前缀 → other（原样展示，不丢不猜）；raw 恒为原样全量。
# 前缀表本身**不在这里定义**（W5b）：真源 = app/services/evidence_prefixes.py，
# 由文件顶部的 import 转出，本模块及全仓的调用方都读同一个名字。

# 各前缀的**值形态**：判断「前缀对了但值是假的」。
# ⚠️ 只用于**产生警告**，绝不用于拒绝 —— 口径（挂账卡已定）：存量裸 UUID 不能被拒。
_EVIDENCE_VALUE_PATTERNS = {
    "note": re.compile(r"^.+$"),
    "doc": re.compile(r"^.+$"),
    # commit：短 sha（7~40 位十六进制）或 ref（字母开头的引用名）
    "commit": re.compile(r"^([0-9a-fA-F]{7,40}|[A-Za-z][\w./~^@{}-]*)$"),
    # 文件：含扩展名的相对路径，或含 / 的路径
    # R54：接受仓内相对、绝对盘符（E:/ 或 E:\）、UNC（//host/share）；
    # 存在性判定见 _evidence_anchor_kind，四类各自分开。
    "file": re.compile(r"^[\w./@-]+\.[A-Za-z0-9]+$|^[\w./@-]+/[\w./@-]+$|^[A-Za-z]:[\\/].+$|^//[^/]+/.+$"),
}
# 裸 UUID（无前缀）：存量数据里出现过 —— 只能警告不能拒
_BARE_UUID = re.compile(
    r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$")


def _evidence_repo_path_missing(value: str) -> bool:
    """仓内相对路径不存在 ⇒ True；判不了的对象一律 False（不冒充不存在）。

    只接受「相对、无盘符、无 .. 逃逸」的 POSIX/Windows 分隔符路径；
    仓库根由本文件位置推导，只读 stat，不抛异常、不写盘。
    """
    import os as _os
    from pathlib import Path as _Path
    v = (value or "").strip().replace("\\", "/")
    if not v or v.startswith("/") or ":" in v.split("/")[0] or ".." in v.split("/"):
        return False
    try:
        root = _Path(__file__).resolve().parents[3]
        return not (root / v).is_file()
    except (OSError, ValueError):
        return False

def _evidence_anchor_kind(head: str, value: str) -> str:
    """把锚点按对象所在侧分成四类，各自给判据。

    返回 one of:
      missing_path           仓内相对路径不存在（R47）
      missing_abs_path       本机绝对盘符路径不存在
      unverifiable_abs        UNC / 不可达盘符（判不了，不冒充不存在）
      unverifiable_page       note: 页 id（hindsight 侧，本机判不了）
      unverifiable_commit     commit:（仓库侧，本机不冒充已核实）
      ok                     已判存在，或该前缀无需存在性判据
    """
    import os as _os
    from pathlib import Path as _Path
    if head == "note":
        return "unverifiable_page"
    if head == "commit":
        return "unverifiable_commit"
    if head not in ("doc", "file"):
        return "ok"
    v = (value or "").strip().replace("\\", "/")
    # 绝对盘符路径：E:/... 或 E:\...
    if len(v) >= 3 and v[1] == ":" and v[2] == "/":
        try:
            return "ok" if _os.path.isfile(value) else "missing_abs_path"
        except (OSError, ValueError):
            return "unverifiable_abs"
    # UNC / 跨机：//host/share —— 本机判不了
    if v.startswith("//"):
        return "unverifiable_abs"
    # 仓内相对路径（R47）
    if not v or v.startswith("/") or ":" in v.split("/")[0] or ".." in v.split("/"):
        return "ok"
    try:
        root = _Path(__file__).resolve().parents[3]
        return "ok" if (root / v).is_file() else "missing_path"
    except (OSError, ValueError):
        return "ok"

def inspect_evidence_refs(refs: list[str] | None) -> list[str]:
    """检查 evidence 引用，**返回警告列表**（空 = 全部合规）。

    ⚠️ **只读、只产生警告** —— 绝不抛异常、绝不拒绝写入。
    兼容口径：存量裸 UUID 不能被拒 ⇒ 校验只能是**软**的。
    调用方把返回值并入 activity detail 的 warnings（复用既有通道，不改响应契约）。
    """
    warnings: list[str] = []
    for ref in refs or []:
        if not isinstance(ref, str) or not ref.strip():
            warnings.append("evidence_ref_empty: 空引用")
            continue
        head, sep, rest = ref.partition(":")
        if sep and head in EVIDENCE_PREFIXES:
            if not rest.strip():
                warnings.append(f"evidence_ref_empty_value: {ref!r}（前缀后没有值）")
                continue
            pat = _EVIDENCE_VALUE_PATTERNS.get(head)
            if pat and not pat.match(rest):
                warnings.append(f"evidence_ref_suspicious: {ref!r}（{head} 的值形态可疑）")
                continue
            # 四类锚点各给判据，绝不混成一个「不存在」。
            # 全部只产生软警告；「判不了」与「判了不存在」严格分开。
            kind = _evidence_anchor_kind(head, rest)
            if kind == "missing_path":
                warnings.append(f"evidence_ref_missing_path: {ref!r}（仓内路径不存在）")
            elif kind == "missing_abs_path":
                warnings.append(f"evidence_ref_missing_abs_path: {ref!r}（本机绝对路径不存在）")
            elif kind == "unverifiable_abs":
                warnings.append(f"evidence_ref_unverifiable_abs: {ref!r}（UNC/跨机路径，本机判不了）")
            elif kind == "unverifiable_page":
                warnings.append(f"evidence_ref_unverifiable_page: {ref!r}（页 id 在 hindsight 侧，本机判不了）")
            elif kind == "unverifiable_commit":
                warnings.append(f"evidence_ref_unverifiable_commit: {ref!r}（commit 在仓库侧，本机不冒充已核实）")
            continue
        if _BARE_UUID.match(ref):
            warnings.append(f"evidence_ref_bare_uuid: {ref!r}（裸 UUID 无前缀 —— "
                            f"约定见 EVIDENCE_PREFIXES {EVIDENCE_PREFIXES}）")
        else:
            warnings.append(f"evidence_ref_no_prefix: {ref!r}（无已知前缀，将按 other 展示）")
    return warnings

# handoff 的 activity 默认条数（D2）；上限由 PAGE_SIZE_MAX 夹住
HANDOFF_ACTIVITY_DEFAULT = 20


def summarize_warning_counts(warnings: list[str] | None) -> dict[str, int]:
    """把 warnings 按类别聚合成可数的机读状态。

    键 = 冒号前的类别名（evidence_ref_* 五类各自独立，不合并）；
    无冒号或非已知类别归 other。纯函数、不读盘、不抛异常。
    """
    counts: dict[str, int] = {}
    for w in warnings or []:
        if not isinstance(w, str) or not w.strip():
            continue
        key = w.split(":", 1)[0].strip()
        if ":" not in w or not key:
            key = "other"
        counts[key] = counts.get(key, 0) + 1
    return counts

def group_evidence(evidence: list | None) -> dict:
    """按前缀把 evidence 分组（note/doc/commit/file/other）+ raw 全量。"""
    groups: dict = {p: [] for p in EVIDENCE_PREFIXES}
    groups["other"] = []
    groups["raw"] = list(evidence or [])
    for ev in evidence or []:
        prefix = ""
        if isinstance(ev, str) and ":" in ev:
            prefix = ev.split(":", 1)[0].strip().lower()
        if prefix in EVIDENCE_PREFIXES:
            groups[prefix].append(ev)
        else:
            groups["other"].append(ev)
    return groups


def summarize_steps(steps) -> "StepSummary":
    """步骤计数（total 含未知状态：未来新增枚举不许被静默漏计 —— T-51 复核 F4）。"""
    summary = StepSummary()
    for s in steps:
        summary.total += 1
        if s.status == "done":
            summary.done += 1
        elif s.status == "in_progress":
            summary.in_progress += 1
        elif s.status == "pending":
            summary.pending += 1
        elif s.status == "failed":
            summary.failed += 1
    return summary


def activity_item(r: ActivityLog) -> dict:
    """activity 条目字段集（GET /api/activity 与 handoff 共用，单一来源）。"""
    return {
        "id": r.id,
        "task_id": r.task_id,
        "actor": r.actor,
        "action": r.action,
        "from_status": r.from_status,
        "to_status": r.to_status,
        "note": r.note,
        "detail": r.detail,
        "created_at": r.created_at.isoformat() if r.created_at else None,
    }


async def _attach_step_summaries(tasks: list[Task], db: AsyncSession) -> None:
    """一次分组查询注入 step_summary 到各 Task ORM 对象（无 N+1）。"""
    if not tasks:
        return
    ids = [t.id for t in tasks]
    rows = await db.execute(
        select(TaskStep.task_id, TaskStep.status, func.count().label("c"))
        .where(TaskStep.task_id.in_(ids))
        .group_by(TaskStep.task_id, TaskStep.status)
    )
    # 聚合为 {task_id: {status: count, ...}}
    agg: dict[str, dict[str, int]] = {}
    for task_id, status, count in rows:
        agg.setdefault(task_id, {})[status] = count
    for t in tasks:
        counts = agg.get(t.id, {})
        done = counts.get("done", 0)
        in_progress = counts.get("in_progress", 0)
        pending = counts.get("pending", 0)
        failed = counts.get("failed", 0)
        # total 按全量计数：未知状态（未来新增枚举）不许被静默漏计（T-51 复核 F4）
        total = sum(counts.values())
        t.step_summary = StepSummary(
            done=done,
            in_progress=in_progress,
            pending=pending,
            failed=failed,
            total=total,
        )


#: 完成态复核的三态标签（**后端单一来源**；前端 `review.ts` 的三态是另一套口径 ——
#:  那个管"凭据齐不齐"，这里管"复核是不是同源"。两者都要，且必须**分得开**）。
REVIEW_STATE_LABELS = {
    # ⚠️ **卡面用语的证据边界**：
    #
    # 原文案是「已复核（**独立**）」—— 而它**无法被机械保证**：
    # `checked` 的判据是「`checked_by` 不等于 {账本锚点, done_by, by} 中的任何一个」，
    # 而**这三个全是自报字符串**。对抗复核实测（一次 POST 即可）：
    #
    # ```
    # POST {source: "agent:ghost", status: "doing"}      -> 201   ← 伪造锚点
    # POST /done {by: "agent:me", checked_by: "agent:me2"} -> 200   ← 同一主体，换个名字
    # 卡面 => review_state=checked | 「已复核（独立）」
    # ```
    #
    # ⇒ **"独立"这个词是我们给不出的保证**。继续写它 = 卡面替一个系统无法验证的命题背书
    #   （这正是本轮反复出现的那个病：**肯定句没有肯定证据**）。
    #
    # 改为「已复核（非同源声明）」—— 陈述**事实**（三个锚点都不等于复核者），
    # 不陈述**保证**（"真的另有其人"）。原词在 tooltip 里保留解释，供人判断。
    "checked": "已复核（非同源声明）",
    # checked_by==done_by 但三锚点都不等 ⇒ review_state 仍是 checked
    # （J-1/CR-4 不许改），但文案必须让人看见「结算者自写」这个事实。
    "checked_settler": "已复核（非同源声明·结算者自写）",
    "checked_settler_partial_evidence": "已复核（非同源声明·结算者自写·证据不完整）",
    # partial_evidence 必须在卡面可见，不能只保留 API 字段。
    # 后端提供专用文案，前端/挂件直接渲染，区分证据不完整与完整的卡。
    "checked_partial_evidence": "已复核（非同源声明·证据不完整）",
    "same_source": "同源复核（作者自证）",
    "partial": "复核信息不全",
    "unchecked": "未复核",
    "none": "未完成",
}


def _norm_actor(v: str | None) -> str:
    """归一化 actor 的首尾空白、大小写和首尾标点；中间标点保留，避免把不同角色合并。闸门与留痕共用此谓词。"""
    s = (v or "").strip().lower()
    # ⚠️ **必须在 `agent:` 之后剥**（P-02 第 3 轮复核抓到）：
    # 第一版写 `s.strip(".:_-")` —— 剥的是**整串**首尾，而 `"agent:.me"` 以 `a` 开头
    # ⇒ **一个字符都剥不掉** ⇒ 实测 `agent:.me` 仍然 200 + 「已复核（独立）」（绕过）。
    # 修后：拆出前缀再剥。
    if s.startswith("agent:"):
        return "agent:" + s[len("agent:"):].strip(".:_-")
    return s.strip(".:_-")


async def _implementer_anchors(db: AsyncSession, task_ids: list[str]) -> dict[str, str]:
    """批量取每张卡的**账本实现者**（一次查询，无 N+1）。

    口径与 `_implementer_of_record` 一致（最早一次 `to_status='doing'` 的 actor），
    只是批量版 —— `_attach_review_state` 要给一批卡算复核态。
    """
    if not task_ids:
        return {}
    rows = await db.execute(
        select(ActivityLog.task_id, ActivityLog.actor, ActivityLog.created_at)
        .where(
            ActivityLog.task_id.in_(task_ids),
            ActivityLog.to_status == "doing",
        )
        .order_by(ActivityLog.created_at.asc(), ActivityLog.id.asc())
    )
    out: dict[str, str] = {}
    for task_id, actor, _created in rows:
        if task_id and task_id not in out and actor:
            out[task_id] = actor
    return out

async def _creator_anchors(db: AsyncSession, task_ids: list[str]) -> dict[str, str]:
    """批量取每张卡的**建卡人**（最早一条 `action="create"` 的 actor）。

    与 `_creator_of_record`（单卡版，闸门在用）同一口径，只是批量 —— 卡面判据要用。
    """
    if not task_ids:
        return {}
    rows = await db.execute(
        select(ActivityLog.task_id, ActivityLog.actor, ActivityLog.created_at)
        .where(
            ActivityLog.task_id.in_(task_ids),
            ActivityLog.action == "create",
        )
        .order_by(ActivityLog.created_at.asc(), ActivityLog.id.asc())
    )
    out: dict[str, str] = {}
    for task_id, actor, _created in rows:
        if task_id and task_id not in out and actor:
            out[task_id] = actor
    return out

async def _attach_review_state(tasks: list[Task], db: AsyncSession) -> None:
    """把完成态复核状态注入卡面，不持久化新字段。

    五态依次为：非 done 为 none；缺 checked_by 为 unchecked；缺 check_method 为 partial；
    checked_by 命中实现者锚点为 same_source；成对凭据且未命中为 checked。
    同源锚点是最早进入 doing 的 actor、owner_hint 和 action=create 的首条 actor。
    done_by 不并入实现者集合：checked_by 等于结算者但不命中三锚点时，
    review_state 仍为 checked，label 单独标记 checked_settler。
    同源判断不依赖 detail.same_source_check 的缺席；最近 done detail 虽被批量读取，
    当前局部映射不参与下方状态分支。
    最早 doing 账本锚点缺失且未判同源时设置 partial_evidence=True；
    即使 owner_hint 或 creator 有值也不能据此承诺证据完整。结算者与 partial_evidence
    同时成立时使用 checked_settler_partial_evidence，其余缺证据使用 checked_partial_evidence。
    """
    if not tasks:
        return
    ids = [t.id for t in tasks]
    rows = await db.execute(
        select(ActivityLog.task_id, ActivityLog.detail, ActivityLog.created_at)
        .where(
            ActivityLog.task_id.in_(ids),
            ActivityLog.action == "done",
        )
        .order_by(ActivityLog.created_at.desc())
    )
    detail_by_task: dict[str, dict] = {}
    for task_id, detail, _created in rows:
        if task_id and task_id not in detail_by_task:
            detail_by_task[task_id] = detail or {}

    # 同源判断要求肯定的归属锚点，不能把缺少 same_source_check 当作独立证明。
    # 缺失锚点必须显式呈现 partial_evidence，结算者另作标签说明。
    anchors = await _implementer_anchors(db, [t.id for t in tasks])
    creators = await _creator_anchors(db, [t.id for t in tasks])
    settler_flags: set[str] = set()
    for t in tasks:
        if (t.status or "") != "done":
            t.review_state = "none"
        elif not t.checked_by:
            t.review_state = "unchecked"
        elif not t.check_method:
            t.review_state = "partial"
        else:
            # Same-source evidence uses the implementer anchor, owner and creator.
            # The settler is reported separately and does not imply implementation ownership.
            cb = _norm_actor(t.checked_by)
            same = cb in {
                _norm_actor(v)
                for v in (anchors.get(t.id), t.owner_hint, creators.get(t.id))
                if v
            }
            anchor = anchors.get(t.id)
            settler_same = bool(t.done_by) and cb == _norm_actor(t.done_by)
            if same:
                t.review_state = "same_source"
            else:
                t.review_state = "checked"
                # 第四锚点（结算者）不并入 same_source（J-1/CR-4），
                # 单独在 label 里标出 —— review_state 仍是 checked。
                if settler_same:
                    settler_flags.add(t.id)
            # Apply the same current predicate to historical rows. Missing anchors remain visible as partial evidence.
            if not same and anchor is None:
                t.partial_evidence = True
        # CR-5：`checked` + 证据不完整 ⇒ 用**专用文案**（否则两种卡看起来一样）
        # B7：checked_by==done_by 但三锚点不等 ⇒ 仍 checked，label 追加「结算者自写」。
        if t.review_state == "checked":
            partial = bool(getattr(t, "partial_evidence", False))
            if t.id in settler_flags:
                t.review_state_label = REVIEW_STATE_LABELS[
                    "checked_settler_partial_evidence" if partial else "checked_settler"
                ]
            elif partial:
                t.review_state_label = REVIEW_STATE_LABELS["checked_partial_evidence"]
            else:
                t.review_state_label = REVIEW_STATE_LABELS["checked"]
        else:
            t.review_state_label = REVIEW_STATE_LABELS.get(t.review_state, "")

async def _attach_scope_conflicts(tasks: list[Task], db: AsyncSession, request=None) -> None:
    """doing 卡的写作用域冲突注入（advisory 展示，非锁）。

    一次查询全部 doing 卡，Python 侧求交集（doing 卡数量小，无 N+1）；
    scope_conflicts 仅对 doing 且 write_scopes 非空的卡非空，其余卡恒 []。

    敏感隔离阶段 2：**候选集必须与调用方的身份同源收窄**。
    修前这里在全表 doing 卡上求交集 ⇒ 可见 doing 卡与敏感 doing 卡只要
    `write_scopes` 重叠（`repo` 相对路径跨项目同名很常见），普通身份的响应里就会
    出现敏感卡的 `{task_id, title, scopes}` —— 标题/id 都是内容泄漏，而路由门禁
    因为端点源码里另有 `visible_child_clause` 会误判为"已接线"。
    ⇒ 非特权身份只与**可见** doing 卡比较；特权身份（`request` 带头命中令牌）不受影响。
    `request=None`（直调端点函数的既有调用）按**非特权**处理（fail-closed）。
    """
    if not tasks:
        return
    doing = [t for t in tasks if t.status == "doing" and t.write_scopes]
    if not doing:
        return
    query = select(Task).where(Task.status == "doing")
    if not is_privileged_request(request):
        query = query.where(visible_child_clause(Task))
    rows = await db.execute(query)
    all_doing = rows.scalars().all()
    scope_map = [
        (t.id, t.title, set(t.write_scopes or []))
        for t in all_doing
        if t.write_scopes
    ]
    for t in doing:
        mine = set(t.write_scopes or [])
        conflicts = []
        for oid, otitle, other_scopes in scope_map:
            if oid == t.id:
                continue
            hits = _overlapping_scopes(mine, other_scopes)
            if hits:
                conflicts.append({"task_id": oid, "title": otitle, "scopes": sorted(hits)})
        t.scope_conflicts = conflicts


def _overlapping_scopes(a: set[str], b: set[str]) -> set[str]:
    """两个写作用域集合的**重叠项**。

    ⚠️ **修前只做精确字符串交集** ⇒ `"backend/app/api"` 与 `"backend/app/api/deps.py"`
    （**父子路径**，多写者场景里最常见的形状）**判不出冲突**。实测：两张 doing 卡
    分别写 `backend/app/api` 与 `backend/app/api/deps.py` ⇒ `scope_conflicts` 恒 `[]`。
    那等于这条 advisory 机制在最需要它的场合**静默失效**（声明式字段反而给人虚假安全感）。

    现在（**双向前缀 + 段边界**）：
      · 归一化分隔符/首尾斜杠/大小写（`backend/app/api/` ≡ `backend/app/api`）；
      · 冲突 ⟺ 相等 或 一方是另一方的**路径前缀**（按 `/` 段边界 —— `app/apix` 不算）；
      · 展示"更宽的那个"（父路径更能说明哪儿撞了）。
    """
    hits: set[str] = set()
    for x in a:
        nx = _norm_scope(x)
        for y in b:
            ny = _norm_scope(y)
            if not nx or not ny:
                continue
            if nx == ny or nx.startswith(ny + "/") or ny.startswith(nx + "/"):
                hits.add(x if len(nx) <= len(ny) else y)
    return hits


def _norm_scope(s: str) -> str:
    """写作用域归一化：去空白与首尾斜杠、反斜杠转正斜杠、小写。"""
    return (s or "").strip().replace("\\", "/").strip("/").lower()


def _validate_step_status(status: str) -> None:
    """校验 status 是否为合法值（非白名单 → 422）。"""
    if status not in STEP_VALID_STATUSES:
        raise HTTPException(
            status_code=422,
            detail=f"step status must be one of {sorted(STEP_VALID_STATUSES)}, got {status!r}",
        )


async def _never_went_through_doing(db: AsyncSession, task_id: str) -> bool:
    """这张卡是否**从未经过 doing**。

    判据（与度量**同口径**，只有这一份）：`activity_log` 里**没有任何**该卡 `to_status='doing'` 的行。
      · 建卡即 doing（`task add --start` / `POST /api/tasks {status:doing}`）⇒ create 那行的
        `to_status` 就是 `doing` ⇒ **算经过**（这正是 M1 要奖励的形态）；
      · 领牌（PATCH status=doing）⇒ 有一行 `to_status='doing'` ⇒ 算经过。

    ⚠️ **只读、只做可见性**（warning + 响应字段 + activity.detail），**绝不阻断结算** ——
    未记录 doing 的完成路径需要可见提示，不因此阻止完成。
    历史一律**不回溯回填**，避免补写并未发生的开工记录。
    """
    row = await db.scalar(
        select(ActivityLog.id)
        .where(ActivityLog.task_id == task_id, ActivityLog.to_status == "doing")
        .limit(1)
    )
    return row is None


async def _incomplete_step_warnings(db: AsyncSession, task_id: str) -> list[str]:
    """done 时统计未完成步骤（T-51 复核 R2/F6：warnings 走 activity detail，不改响应契约）。"""
    rows = await db.execute(
        select(TaskStep.status, func.count())
        .where(TaskStep.task_id == task_id)
        .group_by(TaskStep.status)
    )
    counts = {status: count for status, count in rows}
    incomplete = sum(c for s, c in counts.items() if s != "done")
    if not incomplete:
        return []
    breakdown = ", ".join(f"{s}={c}" for s, c in sorted(counts.items()) if s != "done")
    return [f"{incomplete} step(s) not done ({breakdown})"]


def _check_step_transition(from_status: str, to_status: str) -> None:
    """状态机校验：非法流转 → 409。"""
    allowed = STEP_STATE_MACHINE.get(from_status, set())
    if not allowed:
        raise HTTPException(
            status_code=409,
            detail=f"step is in final status {from_status!r}, no transitions allowed",
        )
    if to_status not in allowed:
        raise HTTPException(
            status_code=409,
            detail=(
                f"step status transition {from_status!r} → {to_status!r} is not allowed. "
                f"Allowed from {from_status!r}: {sorted(allowed)}"
            ),
        )


def register_task_extensions(parent_router: APIRouter) -> None:
    """把 done/note/排期端点挂到 tasks router 上（避免循环 import，由 tasks.py 调用）。"""

    @parent_router.get("/schedule/plan")
    async def schedule_plan(db: AsyncSession = Depends(get_db), request: Request = None):
        """排期计划：只对 open（非 done/dropped）任务做依赖拓扑排序（§11 #8③）。

        - 排序键：priority asc → due_at asc(空=∞) → created_at asc；
        - 环上及被环阻塞的任务进 cycles，不进 plan；
        - blocked_by = 依赖中仍为 open 的任务 id（done/dropped 依赖视为已解除）。

        ⚠️ 敏感隔离阶段 2：普通身份只看得到可见项目的卡（与 `GET /api/tasks` 同源条件）；
        `blocked_by` / `open_count` / `done_excluded` 全部在**收窄后的集合**上计算 ——
        否则计数差就是敏感项目卡数的旁路。
        """
        privileged = is_privileged_request(request)
        query = select(Task)
        if not privileged:
            query = query.where(visible_child_clause(Task))
        result = await db.execute(query)
        all_tasks = result.scalars().all()

        open_tasks = [t for t in all_tasks if t.status not in TASK_STATUS_TERMINAL]
        open_by_id = {t.id for t in open_tasks}

        ordered_ids, cycle_ids = topo_order_tasks(open_tasks)

        def _blocked_by(task: Task) -> list[str]:
            # 保 depends_on 原顺序 + 去重；只保留仍未终态（open）的依赖
            seen, blocked = set(), []
            for dep in task.depends_on or []:
                if dep in open_by_id and dep not in seen:
                    seen.add(dep)
                    blocked.append(dep)
            return blocked

        def _item(task: Task) -> dict:
            return {
                "task_id": task.id,
                "title": task.title,
                "priority": task.priority,
                "due_at": task.due_at.isoformat() if task.due_at else None,
                "status": task.status,
                "depends_on": list(task.depends_on or []),
                "blocked_by": _blocked_by(task),
            }

        cycle_set = set(cycle_ids)
        rank = {tid: i for i, tid in enumerate(ordered_ids)}
        plan_tasks = [t for t in open_tasks if t.id not in cycle_set]
        plan_tasks.sort(key=lambda t: rank[t.id])
        cycle_tasks = [t for t in open_tasks if t.id in cycle_set]
        return {
            "plan": [_item(t) for t in plan_tasks],
            "cycles": [_item(t) for t in cycle_tasks],
            "open_count": len(open_tasks),
            "done_excluded": len(all_tasks) - len(open_tasks),
        }

    @parent_router.post("/{task_id}/done", response_model=TaskResponse)
    async def done_task(
        task_id: str,
        body: TaskDoneBody,
        db: AsyncSession = Depends(get_db),
        actor_from_token: str = Depends(require_write_token),
        client_is_ui: bool = Depends(_client_is_ui),
        request: Request = None,
    ):
        note = _validate_note_required(body.note)
        # E76：显式 by > 写鉴权依赖给的 actor（今天恒 human）> human；并给"by 未到达"发信号
        by, _by_explicit = _resolve_write_actor(body, actor_from_token, unattributed_when_missing=True)
        _warn_identity_missing(_by_explicit, client_is_ui, "POST /api/tasks/{id}/done")
        _validate_expect_status(body.expect_status)
        # T-54：完成凭据入参先过白名单（非法值 422，绝不落库）
        checked_by = _validate_checked_by(body.checked_by)
        check_method = _validate_check_method(body.check_method)

        task = await db.get(Task, task_id)
        if not task:
            raise HTTPException(status_code=404, detail="Task not found")
        # 敏感隔离阶段 3 写闸：隐藏项目的卡 ⇒ 403（读侧 404；写侧 403 是既定不对称）。
        # 注意本端点会在后面触发纸条消费结算（settle_note_consumption）—— 那是对
        # `note:` 引用行的真实写入 ⇒ 引用隐藏纸条同样要拦（否则普通身份能通过
        # 一张*可见*卡去改隐藏纸条的 consumed_at，且响应 warnings 会回显它）。
        if await hidden_from_request(db, task.project_id, request):
            raise HTTPException(status_code=403, detail=WRITE_FORBIDDEN_DETAIL)
        await require_write_visible(
            db, request,
            note_ids=extract_note_refs(task.source, task.evidence)
            + extract_note_refs(None, body.check_evidence),
        )

        # §5.3.6 CAS：agent 乐观锁 —— expect_status 与当前状态不符 → 409 conflict
        if body.expect_status is not None and task.status != body.expect_status:
            raise HTTPException(
                status_code=409,
                detail=f"status conflict: expect {body.expect_status}, actual {task.status}",
            )

        # 已完成重复 done：不报错，记 duplicate_complete（§5.3.7 L2 层防护）
        # T-54：重复 done 不落复核凭据、也不受二次检测硬闸约束 —— 它不改变任何事实，
        # 不该因为新字段变成新的报错源（spec 验收⑩）。
        if task.status == "done":
            await record_activity(
                db,
                task_id=task.id,
                actor=by,
                action="duplicate_complete",
                from_status=task.status,
                to_status=task.status,
                note=note,
                detail={"endpoint": "POST /api/tasks/{id}/done", "duplicate": True},
            )
            await db.commit()
            await db.refresh(task)
            await _attach_step_summaries([task], db)
            await _attach_review_state([task], db)
            return task

        # T-54 硬闸（默认关）：**只管「带凭据直接结算」**，不再堵「完工待复核」。
        # 缺少凭据的完成先进入「待复核」，带凭据直接结算才检查复核字段：
        #   · done **不带** checked_by/check_method ⇒ 这是「完工待复核」：允许落 unchecked，
        #     由 POST /review（唯一减项）独立复核；
        #   · done **带任一**凭据 ⇒ 这是「复核者直接结算」：仍走 _validate_second_check
        #     （开闸时：缺一/同源/开卡人 ⇒ 422；关闸时维持原软行为）。
        # 把**开卡人**一并传进去（policy 要求 != 实现者 且 != 开卡人）。
        # 锚点从 activity 查（不是 tasks.source —— 那个可被 PATCH 改写）。
        # ⚠️ `_validate_second_check` 是**同步**函数（只做判据、不碰库）⇒ 不能 await；
        #    查开卡人那一步是异步的，所以先 await 出来再传进去。
        # ★ **锚点只算一次，闸门 / 卡面 / 留痕三处共用**：
        #    修前 `done_detail` 在下面**自己又算了一遍**，用的还是本仓已判为错的旧判据
        #    （`checked_by == (owner_hint or by)`）⇒ **同一事实三套判据**，
        #    且留痕层比卡面层**更松**（可复现分歧：claim→PATCH owner_hint=第三方→自证，
        #    卡面 same_source 而留痕 same_source_check=False）。
        _creator = await _creator_of_record(db, task.id)
        _implementer = await _implementer_of_record(db, task.id)
        _prior_done_by = task.done_by

        # ★ 只在「带凭据直接结算」时校验独立性；无凭据的 done = 完工待复核，放行。
        if checked_by is not None or check_method is not None:
            _validate_second_check(
                by, checked_by, check_method, task.owner_hint,
                creator=_creator,
                implementer_of_record=_implementer,
                # ⚠️ 传**库里原有的** done_by（本请求之前的值），**不是 `by`** ——
                # 后者是本次结算者，并进实现者集合会让标准形态恒被拒（见函数内注释）。
                prior_done_by=_prior_done_by,
            )

        from_status = task.status
        task.status = "done"
        # 遗留 #1 时区修复：completed_at 写入 aware UTC（带 tzinfo），输出层统一 +00:00
        task.completed_at = datetime.now(timezone.utc)
        # T-35：完成备注与完成者落库 —— 卡片要显示「✓ 备注」与完成者（原型 taskCard）。
        # 备注语义本来只进 activity/谱系，UI 展示需要一份就地副本，避免前端再查账本。
        task.completed_note = note
        task.done_by = by
        # T-54：完成凭据落库（与 completed_at 同型：aware UTC，输出层补 tzinfo）。
        # 未提供 → 三列保持 NULL：NULL = 没记录，不是「复核没过」（老卡同义）。
        task.checked_by = checked_by
        task.check_method = check_method
        task.checked_at = (
            datetime.now(timezone.utc) if (checked_by or check_method) else None
        )
        # T-54：复核证据并入 evidence（沿用既有前缀约定 note:/doc:/commit:/file:，
        # 不新增第四套语法；重复引用不重复追加）
        if body.check_evidence:
            merged = list(task.evidence or [])
            for ref in body.check_evidence:
                if ref not in merged:
                    merged.append(ref)
            task.evidence = merged
        # T-51 复核 R2：done 时未完成步骤的 warnings 走 activity detail（Preflight 定稿，
        # 响应契约零改动 —— 不 409、不拦完成，只让账本可见）
        warnings = await _incomplete_step_warnings(db, task.id)
        # evidence 引用形态检查 —— **只警告不拒绝**
        # （存量裸 UUID 不能被拒 ⇒ 校验只能是软的）。复用同一 warnings 通道。
        warnings = warnings + inspect_evidence_refs(body.check_evidence)
        # **从未经过 doing** 必须可见（软限制：不阻断，但不许静默）
        never_doing = await _never_went_through_doing(db, task.id)
        if never_doing:
            warnings = warnings + [
                "never_doing: 这张卡从未经过 doing（账本里没有 to_status='doing' 的行）"
                "—— 「开工即挂进行中」没做到；下次用 `tridea task add --start`（建卡即 doing）"
            ]
        # done 时 by != owner_hint → 告警留痕（不阻断）；human 天然越权
        if task.owner_hint and by != "human" and by != task.owner_hint:
            warnings = warnings + [f"owner_mismatch: done by {by}, owner_hint {task.owner_hint}"]
        done_detail: dict = {
            "endpoint": "POST /api/tasks/{id}/done",
            "expect_status": body.expect_status,
        }
        if warnings:
            done_detail["warnings"] = warnings
            done_detail["warning_counts"] = summarize_warning_counts(warnings)
        if never_doing:
            # 库里留一个**机读**字段（与 warning 文案分开：文案会改，判据不能）
            done_detail["never_doing"] = True
        # T-54 软规则（**默认永不阻塞**：不改状态、不 409、不 422，只在账本里标注）——
        # 缺复核者 → unchecked；复核者与实现者同源 → same_source_check。
        # 实现者判据：owner_hint 优先，为空时用本次 done 的 by。
        if checked_by:
            done_detail["checked_by"] = checked_by
        if check_method:
            done_detail["check_method"] = check_method
        if not checked_by:
            done_detail["unchecked"] = True
        # ★ **判据与闸门/卡面统一**。
        #
        # 修前这里是 `checked_by == (task.owner_hint or by)` —— **本仓已明文判为错的那一套**
        # （同文件下面 `_attach_review_state` 的注释逐字写着「旧判据（`checked_by == owner_hint or by`）
        # 正是 CR-4 判为**错**的那一套 ⇒ 删除回落，统一走三个锚点」）。
        # ⇒ 他们删掉了卡面对该字段的**读**，却把用旧判据的**写**留在了这里。
        #
        # 后果（可复现）：`claim → PATCH owner_hint=第三方 → by=me checked_by=me`
        #   · 卡面 `review_state = same_source`（判对了）；
        #   · 而 `done_detail.same_source_check = False`（判错了）⇒ **同一事实两套结论**。
        #   且两处文档把它当承诺引用（`DoneNoteModal.tsx`「服务端会在 activity 记 same_source_check 留痕」、
        #   `review.ts`「后端从 activity.detail.same_source_check 推出来」）⇒ 对这类卡那两句是假话。
        #
        # 修法：**复用上面已经算好的同一批锚点**（与闸门、与卡面同源）——
        # 实现者集合 = {账本锚点, owner_hint, 建卡人}（**不含 `by`**，理由见 `_validate_second_check` 内注释）。
        _impl_anchors = {
            x for x in (_implementer, task.owner_hint, _creator) if x
        }
        if any(_norm_actor(checked_by) == _norm_actor(x) for x in _impl_anchors):
            done_detail["same_source_check"] = True
        await record_activity(
            db,
            task_id=task.id,
            actor=by,
            action="done",
            from_status=from_status,
            to_status="done",
            note=note,
            detail=done_detail,
        )
        # §2.4 写入时机之一：任务完成写谱系节点（action=complete，决策理由=done 的 note）
        await record_lineage(
            db,
            node_type="complete",
            source_ref=task.id,
            project_id=task.project_id,
            note=note,
            actor=by,
        )
        # T-44 消费闭环：任务进终态 → 尝试结算其引用的纸条（source + evidence 里的 note:<id>）
        # dropped 结算点在 PATCH 的 status 分支，两处共用 settle_note_consumption。
        # source=insight:<id> 的任务（adopted 建议生成）还要**回溯该建议的
        # evidence/rationale 纸条引用** —— 消费点转移到任务后，done 是链上最后一个终态事件，
        # 不回溯则「dismiss 先行 + 任务 done 收尾」的纸条永远等不到结算。
        # 「无其他 open 路径才置位」的语义在 settle_note_consumption 内原样保持。
        # ── 敏感隔离：**间接写**的引用集合也要过滤 ─────────────
        # 可见卡的 `source=insight:<id>` 会回溯该建议的 evidence/rationale 纸条引用；
        # 若该建议已隐藏（或引用里含隐藏纸条），普通身份**已知 id** 也可能借这张可见卡
        # 的 done 事件去改隐藏纸条的 consumed_at/consumed_reason ⇒ 剔除隐藏 id 后再结算。
        # 不 403：卡片本身的完成是合法事件，只把它的结算范围收窄到可见纸条。
        # 特权身份不筛（它本来就看得见这些纸条）。
        note_refs = await extract_task_note_refs(db, task.source, task.evidence)
        note_refs, hidden_settle_skipped = await visible_note_ids(
            db, note_refs, privileged=is_privileged_request(request)
        )
        if hidden_settle_skipped:
            logger.info(
                "SENSITIVE_SKIP path=task_done_settlement reason=hidden_note "
                "count=%d task_id=%s", hidden_settle_skipped, task.id,
            )
        await settle_note_consumption(
            db,
            note_refs,
            reason=f"task:{task.id} done",
        )
        await db.commit()
        await db.refresh(task)
        # T-51 复核 R1：写端点响应也要带真实 step_summary（前端直接采信响应渲染进度条）
        await _attach_step_summaries([task], db)
        await _attach_review_state([task], db)
        # 响应体**醒目回显**"从未经过 doing"（软提示：不改状态、不拦结算）
        task.never_doing = never_doing
        return task

    @parent_router.post("/{task_id}/note", response_model=TaskResponse)
    async def add_task_note(
        task_id: str,
        body: TaskNoteBody,
        db: AsyncSession = Depends(get_db),
        actor_from_token: str = Depends(require_write_token),
        client_is_ui: bool = Depends(_client_is_ui),
        request: Request = None,
    ):
        note = _validate_note_required(body.note)
        by, _by_explicit = _resolve_write_actor(body, actor_from_token, unattributed_when_missing=True)
        _warn_identity_missing(_by_explicit, client_is_ui, "POST /api/tasks/{id}/note")
        task = await db.get(Task, task_id)
        if not task:
            raise HTTPException(status_code=404, detail="Task not found")
        # 敏感隔离阶段 3 写闸：隐藏项目的卡 ⇒ 403（写 403 / 读 404 的既定不对称）。
        if await hidden_from_request(db, task.project_id, request):
            raise HTTPException(status_code=403, detail=WRITE_FORBIDDEN_DETAIL)
        # 留言通道（§5.3.6 ④）：不改状态，只留痕 —— 人为干预 agent 任务的唯一入口
        await record_activity(
            db,
            task_id=task.id,
            actor=by,
            action="note",
            from_status=task.status,
            to_status=task.status,
            note=note,
            detail={"endpoint": "POST /api/tasks/{id}/note"},
        )
        await db.commit()
        await db.refresh(task)
        await _attach_step_summaries([task], db)
        await _attach_review_state([task], db)
        return task

    @parent_router.post("/{task_id}/review", response_model=TaskResponse)
    async def review_task(
        task_id: str,
        body: TaskReviewBody,
        db: AsyncSession = Depends(get_db),
        actor_from_token: str = Depends(require_write_token),
        client_is_ui: bool = Depends(_client_is_ui),
        request: Request = None,
    ):
        """WS-E：**独立复核**入口 —— 「待复核」队列唯一合法的减项路径。

        ## 事后复核入口

        done 对已完成卡走 duplicate_complete，不落凭据；PATCH 显式拒绝复核三键。
        这两条路径不能补齐事后复核，本端点提供独立写入口：
        **只写凭据三列 + evidence，不改状态、不改 done_by、不碰 completed_note**。

        ## 硬性要求（逐条对应测试）

        1. 只允许 `status=done` ⇒ 其余 **409**（错误信息带当前状态，照着能改）；
        2. 复核者必须**独立** ⇒ 命中实现者/开卡人/归属人/结算者任一惊人 **422**，
           判据**复用** `_implementer_of_record` / `_creator_of_record`（不另写一套）；
        3. 重复 review ⇒ **200** + activity `duplicate_review`，**不改事实**
           （不重写凭据、不动 checked_at、不重复追加 evidence）；
        4. `by` 是本次操作的留痕 actor，`checked_by` 是真正做复核的人；
           **两者可以是同一人**（复核者自己提交复核），不要求不等 —— 独立性只由
           `checked_by` 对锚点判定（见 `_validate_reviewer_independence`）。

        ## 两个不同的判据

        · 卡面 `review_state` 回答「复核者是否作者方」：三锚点（账本实现者 / owner_hint /
          建卡人），**不含 done_by**（CR-4/J-1 的回归钉）；
        · 本端点 422 回答「这条复核记录是否由本卡结算者自写」：四锚点，多一个 done_by。
        命中 done_by **单独出现**时，端点 422 而卡面仍是 `checked`（不是 same_source）——
        两个问题不同，错误文案与卡面标签分别说明，不合并。

        ## 与 done 的关系（硬约束：done 语义一字不改）

        done 的 `duplicate_complete` 分支**刻意不落凭据**（重复完成不改变任何事实），
        本端点不改那条 —— 它解的是"当时没复核、事后真复核了"这个**不同**的场景。
        """
        note = _validate_note_required(body.note)
        by, _by_explicit = _resolve_write_actor(body, actor_from_token, unattributed_when_missing=True)
        _warn_identity_missing(_by_explicit, client_is_ui, "POST /api/tasks/{id}/review")
        # 复核两项必填（与 done 的可选语义刻意不同）；校验器全部复用既有实现
        checked_by, check_method = _validate_review_fields(body.checked_by, body.check_method)

        task = await db.get(Task, task_id)
        if not task:
            raise HTTPException(status_code=404, detail="Task not found")
        # 敏感隔离阶段 3 写闸：隐藏项目的卡 ⇒ 403；引用隐藏纸条也拦（本端点会把
        # check_evidence 并进 task.evidence，后续消费结算会写那些纸条行）。
        if await hidden_from_request(db, task.project_id, request):
            raise HTTPException(status_code=403, detail=WRITE_FORBIDDEN_DETAIL)
        await require_write_visible(
            db, request,
            note_ids=extract_note_refs(task.source, task.evidence)
            + extract_note_refs(None, body.check_evidence),
        )

        # 硬性要求 ①：只允许 status=done。其余一律 409（**不是 422**：
        # 状态不匹配是冲突，形态错误才是 422 —— 与 done 的 expect_status CAS 同范式）。
        # 错误信息带当前状态 + 合法值 ⇒ 调用方照着能改，不用回来问。
        if (task.status or "") != "done":
            raise HTTPException(
                status_code=409,
                detail=(
                    f"review 只允许 status=done 的卡（当前 status={task.status!r}）——"
                    "未完成的卡请先 POST /api/tasks/{id}/done"
                ),
            )

        # 硬性要求 ②：复核者独立性。锚点从 activity 账本查（**复用** done 硬闸与
        # 卡面在用的同一对函数），不用可 PATCH 改写的 tasks.source 当判据。
        _creator = await _creator_of_record(db, task.id)
        _implementer = await _implementer_of_record(db, task.id)
        _validate_reviewer_independence(
            checked_by,
            creator=_creator,
            implementer_of_record=_implementer,
            owner_hint=task.owner_hint,
            done_by=task.done_by,
        )

        # 硬性要求 ③：重复 review ⇒ 200 + duplicate_review，**不改任何事实**。
        # 判据 = 库里已有凭据（说明已有人复核过）。与 done 的 duplicate_complete
        # 同范式：重复动作只留痕，不二次落库、不动 checked_at。
        if task.checked_by and task.check_method:
            await record_activity(
                db,
                task_id=task.id,
                actor=by,
                action="duplicate_review",
                from_status=task.status,
                to_status=task.status,
                note=note,
                detail={
                    "endpoint": "POST /api/tasks/{id}/review",
                    "duplicate": True,
                    # 既存凭据原样回显（让重复请求能看到"上次是谁复核的"）
                    "existing_checked_by": task.checked_by,
                    "existing_check_method": task.check_method,
                },
            )
            await db.commit()
            await db.refresh(task)
            await _attach_step_summaries([task], db)
            await _attach_review_state([task], db)
            return task

        # 正式落库：**只写凭据三列 + evidence**。
        # ⚠️ 刻意不写 status / completed_at / done_by / completed_note ——
        #    那些是 done 的职责；review 若也写就会造出"第二条能改完成事实的路径"。
        task.checked_by = checked_by
        task.check_method = check_method
        task.checked_at = datetime.now(timezone.utc)
        # 复核证据并入 evidence（沿用既有前缀约定 note:/doc:/commit:/file:，
        # 不新增第四套语法；重复引用不重复追加 —— 与 done 的合并逻辑同口径）
        if body.check_evidence:
            merged = list(task.evidence or [])
            for ref in body.check_evidence:
                if ref not in merged:
                    merged.append(ref)
            task.evidence = merged
        # evidence 引用形态检查 —— **只警告不拒绝**
        # （存量裸 UUID 不能被拒 ⇒ 校验只能是软的）。复用同一 warnings 通道，
        # 只进 activity detail，不影响落库。
        warnings = inspect_evidence_refs(body.check_evidence)
        review_detail: dict = {
            "endpoint": "POST /api/tasks/{id}/review",
            "checked_by": checked_by,
            "check_method": check_method,
        }
        if body.check_evidence:
            review_detail["check_evidence"] = list(body.check_evidence)
        if warnings:
            review_detail["warnings"] = warnings
            review_detail["warning_counts"] = summarize_warning_counts(warnings)
        # 硬性要求 ④ 的留痕：本端点的 action=review（与 done 的 action=done 分开），
        # detail 带三个凭据键 ⇒ 账本里能直接 grep 出"这次复核是谁、用什么方法"。
        await record_activity(
            db,
            task_id=task.id,
            actor=by,
            action="review",
            from_status=task.status,
            to_status=task.status,
            note=note,
            detail=review_detail,
        )
        await db.commit()
        await db.refresh(task)
        # T-51 复核 R1：写端点响应也要带真实 step_summary（前端直接采信响应渲染进度条）
        await _attach_step_summaries([task], db)
        # ★ 卡面复核态**即时刷新**：写完凭据后 review_state 应从 unchecked → checked。
        #    不重算的话，同一张卡的"列表页徽标"与"复核动作的响应"会短暂不一致。
        await _attach_review_state([task], db)
        return task

    # ------------------------------------------------------------------
    # T-51：task_steps 路由
    # ------------------------------------------------------------------

    @parent_router.post("/{task_id}/steps", status_code=200)
    async def create_steps(
        task_id: str,
        body: StepCreateBody,
        db: AsyncSession = Depends(get_db),
        actor_from_token: str = Depends(require_write_token),
        client_is_ui: bool = Depends(_client_is_ui),
        request: Request = None,
    ):
        task = await db.get(Task, task_id)
        if not task:
            raise HTTPException(status_code=404, detail="Task not found")
        # 敏感隔离阶段 3 写闸：给隐藏项目的卡拆步 ⇒ 403。
        if await hidden_from_request(db, task.project_id, request):
            raise HTTPException(status_code=403, detail=WRITE_FORBIDDEN_DETAIL)

        # T-51 复核 R3④/F5：创建时的 by 落 assignee（谁拆步谁署名，消除 CLI 死参数）
        # E76：解析口径与 done/note 同一处（显式 by > 鉴权依赖 actor > human）+ 身份信号
        by, _by_explicit = _resolve_write_actor(body, actor_from_token, unattributed_when_missing=True)
        _warn_identity_missing(_by_explicit, client_is_ui, "POST /api/tasks/{id}/steps")

        # 收集 titles
        titles = []
        if body.steps:
            titles = [s.title for s in body.steps]
        elif body.title:
            titles = [body.title]

        if not titles:
            raise HTTPException(status_code=422, detail="at least one step title required")

        # 查询已有 steps（按 title 去重）
        existing_rows = await db.execute(
            select(TaskStep).where(
                TaskStep.task_id == task_id,
                TaskStep.title.in_(titles),
            )
        )
        existing_map: dict[str, TaskStep] = {}
        for step in existing_rows.scalars().all():
            existing_map[step.title] = step

        # 查询当前最大 seq
        max_seq_row = await db.execute(
            select(func.max(TaskStep.seq)).where(TaskStep.task_id == task_id)
        )
        max_seq = max_seq_row.scalar() or 0

        created = 0
        reused = 0
        items: list[TaskStep] = []

        for title in titles:
            if title in existing_map:
                existing = existing_map[title]
                # done/failed 态复用不重置状态
                items.append(existing)
                reused += 1
            else:
                max_seq += 1
                step = TaskStep(
                    task_id=task_id,
                    seq=max_seq,
                    title=title,
                    status="pending",
                    assignee=by,
                )
                db.add(step)
                items.append(step)
                created += 1

        await db.flush()
        for step in items:
            await db.refresh(step)
        # T-51 复核 F7：steps 写入留痕 activity（对齐 SKILL.md「所有写入落 activity_log」）
        await record_activity(
            db,
            task_id=task_id,
            actor=by,
            action="steps_add",
            note=body.title or None,
            detail={
                "endpoint": "POST /api/tasks/{id}/steps",
                "titles": titles,
                "created": created,
                "reused": reused,
            },
        )
        await db.commit()

        total = len(items)
        return StepCreateResponse(
            items=[StepResponse.model_validate(s) for s in items],
            total=total,
            created=created,
            reused=reused,
        )

    @parent_router.get("/{task_id}/steps")
    async def list_steps(
        task_id: str,
        db: AsyncSession = Depends(get_db),
        request: Request = None,
    ):
        task = await db.get(Task, task_id)
        if not task:
            raise HTTPException(status_code=404, detail="Task not found")
        # 敏感隔离阶段 2：普通身份读敏感项目卡的步骤 ⇒ 404（与卡不存在同款）。
        if await hidden_from_request(db, task.project_id, request):
            raise HTTPException(status_code=404, detail="Task not found")

        rows = await db.execute(
            select(TaskStep)
            .where(TaskStep.task_id == task_id)
            .order_by(TaskStep.seq)
        )
        steps = rows.scalars().all()

        summary = summarize_steps(steps)

        return {
            "items": [StepResponse.model_validate(s) for s in steps],
            "summary": summary.model_dump(),
        }

    @parent_router.patch("/steps/{step_id}")
    async def update_step_status(
        step_id: str,
        body: StepStatusUpdate,
        db: AsyncSession = Depends(get_db),
        actor_from_token: str = Depends(require_write_token),
        client_is_ui: bool = Depends(_client_is_ui),
        request: Request = None,
    ):
        step = await db.get(TaskStep, step_id)
        if not step:
            raise HTTPException(status_code=404, detail="Step not found")
        # 敏感隔离阶段 3 写闸：步骤本身的归属走它所属任务的 project_id ⇒ 隐藏项目 ⇒ 403。
        step_task = await db.get(Task, step.task_id) if step.task_id else None
        if step_task is not None and await hidden_from_request(
            db, step_task.project_id, request
        ):
            raise HTTPException(status_code=403, detail=WRITE_FORBIDDEN_DETAIL)

        to_status = body.status.strip() if body.status else ""
        _validate_step_status(to_status)
        _check_step_transition(step.status, to_status)

        # 记录旧状态供时间戳更新
        from_status = step.status
        step.status = to_status

        now = datetime.now(timezone.utc)
        # 进入 in_progress → 记 started_at
        if to_status == "in_progress" and step.started_at is None:
            step.started_at = now
        # 进入 done/failed → 记 completed_at
        if to_status in ("done", "failed") and step.completed_at is None:
            step.completed_at = now
        # failed→pending → 清除时间戳（重试）
        if to_status == "pending":
            step.started_at = None
            step.completed_at = None

        # 设置 assignee（by 字段）；E76：同一解析口径 + 身份信号
        by, _by_explicit = _resolve_write_actor(body, actor_from_token, unattributed_when_missing=True)
        _warn_identity_missing(_by_explicit, client_is_ui, "PATCH /api/tasks/steps/{step_id}")
        step.assignee = by

        # T-51 复核 F7：状态变更留痕 activity（from/to + 步骤定位，人工/agent 皆可见）
        await record_activity(
            db,
            task_id=step.task_id,
            actor=by,
            action="step_status",
            from_status=from_status,
            to_status=to_status,
            note=step.title,
            detail={
                "endpoint": "PATCH /api/tasks/steps/{step_id}",
                "step_id": step.id,
                "seq": step.seq,
            },
        )
        await db.commit()
        await db.refresh(step)
        return StepResponse.model_validate(step)

    # ------------------------------------------------------------------
    # L6 交接：接手包聚合（只读，免 token）
    # ------------------------------------------------------------------

    #: 本端点接受的 query 参数名（守卫见 query_guard）。
    _HANDOFF_PARAMS = frozenset({"activity_size"})

    @parent_router.get("/{task_id}/handoff")
    async def task_handoff(
        request: Request,
        task_id: str,
        activity_size: int = Query(default=HANDOFF_ACTIVITY_DEFAULT, ge=1),
        db: AsyncSession = Depends(get_db),
    ):
        """接手包：接手者一条命令拿全上下文（卡 + 步骤 + 最近 activity + 引用清单）。

        只读、免 token（与 GET /api/tasks/{id} 同规则）。
        docs 字段恒为 null：容器内看不到仓内文件，长文存在性由 CLI 侧判（D2/D4），
        这里**不许**用 false 伪装成「已核实不存在」。

        未声明的 query 参数（如 `?size=50`、`?limit=`）一律 **422** ——
        本端点的窗口参数只有 `activity_size`。
        
        """
        reject_unknown_query(request, _HANDOFF_PARAMS, endpoint="GET /api/tasks/{id}/handoff")
        task = await db.get(Task, task_id)
        if not task:
            raise HTTPException(status_code=404, detail="Task not found")
        # 敏感隔离阶段 2：接手包会把卡片全文/步骤/activity 一次带出 ⇒ 必须与
        # `GET /api/tasks/{id}` 同款 404（否则它就成了绕过单卡过滤的后门）。
        if await hidden_from_request(db, task.project_id, request):
            raise HTTPException(status_code=404, detail="Task not found")

        # 与 GET /api/tasks/{id} 对齐：step_summary / scope_conflicts 不能缺失
        await _attach_step_summaries([task], db)
        await _attach_review_state([task], db)
        # 敏感隔离阶段 2 / A2：把请求身份传进去（候选集须与本请求的可见面同源）
        await _attach_scope_conflicts([task], db, request)

        step_rows = await db.execute(
            select(TaskStep)
            .where(TaskStep.task_id == task_id)
            .order_by(TaskStep.seq)
        )
        steps = step_rows.scalars().all()

        total = await db.scalar(
            select(func.count()).select_from(ActivityLog).where(ActivityLog.task_id == task_id)
        )
        eff_size = min(activity_size, PAGE_SIZE_MAX)
        rows = (
            await db.execute(
                select(ActivityLog)
                .where(ActivityLog.task_id == task_id)
                .order_by(ActivityLog.created_at.desc())
                .limit(eff_size)
            )
        ).scalars().all()

        return {
            "card": TaskResponse.model_validate(task),
            "steps": {
                "items": [StepResponse.model_validate(s) for s in steps],
                "summary": summarize_steps(steps).model_dump(),
            },
            "activity": {
                "items": [activity_item(r) for r in rows],
                "total": total or 0,
                "size": eff_size,
            },
            "evidence": group_evidence(task.evidence),
            "docs": None,
            # T-54：接手包自带操作契约（授权动作 + 结算纪律 + 版本号）。
            # 既有五键 card/steps/activity/evidence/docs 结构不变，本段是纯新增。
            "policy": {
                "version": POLICY_VERSION,
                "authorized_actions": AUTHORIZED_ACTIONS,
                "settlement": SETTLEMENT_POLICY,
            },
        }


#: 本端点接受的 query 参数名（守卫见 query_guard）。
#  ⚠️ 修前 `?offset=100` 被**静默忽略**：`offset=0/200/400` 返回的首条 id 完全相同 ⇒
#  「全量审计」经 HTTP 悄悄退化成「最新 200 条」，而两者看起来一模一样。
#  本端点的翻页参数是 `page`（1 起），**没有** offset 语义 —— 写 offset 现在会 422。
_ACTIVITY_LIST_PARAMS = frozenset({"task_id", "actor", "action", "page", "size"})


@activity_router.get("")
async def list_activity(
    request: Request,
    task_id: str | None = Query(default=None),
    actor: str = Query(default=""),
    action: str = Query(default=""),
    page: int = Query(default=1, ge=1),
    size: int = Query(default=50, ge=1),
    db: AsyncSession = Depends(get_db),
):
    reject_unknown_query(request, _ACTIVITY_LIST_PARAMS, endpoint="GET /api/activity")
    conditions = []
    # 敏感隔离阶段 2：审计流没有 project_id 列 ⇒ 用 `visible_activity_clause()` 的
    # 确定性归属链（task_id → tasks、detail 的 project_id/slug/note_id/entry_id/
    # spec_id/insight_id）。条件加在 total 的那份查询里 ⇒ total 与 items 同口径
    # （不会"总数含敏感、列表不含"）。
    if not is_privileged_request(request):
        conditions.append(visible_activity_clause())
    if task_id:
        conditions.append(ActivityLog.task_id == task_id)
    if actor:
        conditions.append(ActivityLog.actor == actor)
    if action:
        conditions.append(ActivityLog.action == action)

    total_q = select(func.count()).select_from(ActivityLog)
    for cond in conditions:
        total_q = total_q.where(cond)
    total = await db.scalar(total_q)

    eff_size = min(size, PAGE_SIZE_MAX)
    query = select(ActivityLog)
    for cond in conditions:
        query = query.where(cond)
    # 既有动作
    query = query.order_by(ActivityLog.created_at.desc()).offset((page - 1) * eff_size).limit(eff_size)
    rows = (await db.execute(query)).scalars().all()
    return {
        "total": total or 0,
        "items": [activity_item(r) for r in rows],
    }


# ---------------------------------------------------------------------------
# **按卡批量取最新动态**（一次请求、一次查询、纯读）
#
# 为什么要有它：任务板折叠行的「最新」行原先读**全局** `/api/activity?size=200`，
# 窗口外的卡只能写「近 200 条窗口内无动态」—— 把"我没查到"说成了"没有"的近亲
# （E25 复核抓过同一族的自相矛盾）。窗口只会往前滑、这类卡只会变多，所以正解是
# **一次按卡批量**取（前端仍只发 1 个请求，不是 N+1）。
#
# 契约要点（前端照此接线）：
#   · 请求：`GET /api/activity/latest?task_ids=id1,id2,id3`（**逗号分隔**；去重保序）
#   · 响应 `items`：**每个请求到的 id 都有键**，值 = 该卡最新一条（形状与列表端点
#     `activity_item` 完全一致）或 **null**；`null` = **这张卡确实没有动态**
#     （前端据此与"没查"区分：键不存在才是"没查/没返回"，本端点保证键必在）
#   · 排序：`created_at` 最新（**不用 id 当时间序** —— uuid 无序，复核者踩过）；
#     `created_at` 相同才用 id 兜底，仅为确定性，不代表时间先后
#   · `no_activity`：值为 null 的 id 列表（对账用；**语义是"这张卡没动态"，不是"没查"**）
#   · 上限 `ACTIVITY_LATEST_MAX_IDS`：超限 **422**（**不截断** —— 静默截断就是另一种"把取不到说成没有"）
#   · 空参/空段（`""`、`"a,,b"`、纯空白）⇒ **422**；未知/不存在的 id ⇒ 与"无动态"同样 `null`（有键）
# ---------------------------------------------------------------------------
ACTIVITY_LATEST_MAX_IDS = 200


#: 本端点接受的 query 参数名（守卫见 query_guard）。
_LATEST_ACTIVITY_PARAMS = frozenset({"task_ids"})


@activity_router.get("/latest")
async def latest_activity(
    request: Request,
    task_ids: str = Query(default="", description="逗号分隔的 task_id 列表（≤200）"),
    db: AsyncSession = Depends(get_db),
):
    """按卡批量取最新一条 activity（一次查询；纯读，不写库）。"""
    reject_unknown_query(request, _LATEST_ACTIVITY_PARAMS, endpoint="GET /api/activity/latest")
    raw = [t.strip() for t in (task_ids or "").split(",")]
    if any(not t for t in raw):
        raise HTTPException(
            status_code=422,
            detail=(
                "task_ids 必须是非空的逗号分隔 id 列表"
                "（缺参/空串/连续逗号/纯空白段一律 422，不做静默忽略）"
            ),
        )
    ids: list[str] = []
    for t in raw:
        if t not in ids:
            ids.append(t)  # 去重保序：调用方传重复 id 也只回一个键
    if len(ids) > ACTIVITY_LATEST_MAX_IDS:
        raise HTTPException(
            status_code=422,
            detail=(
                f"task_ids 最多 {ACTIVITY_LATEST_MAX_IDS} 个（收到 {len(ids)}）—— "
                "请分批请求；本端点**不截断**（截断会让调用方误以为未返回的卡没有动态）"
            ),
        )

    # 一次查询：窗口函数按 task_id 分区、created_at 最新取 rn=1。
    # 为什么用窗口函数而不是 `IN` + Python 去重：后者会把该卡**全部**历史拉回来
    # （29 张卡可能上千行），窗口函数让库只回"每卡一条"。
    ranked = (
        select(
            ActivityLog,
            func.row_number()
            .over(
                partition_by=ActivityLog.task_id,
                # 主序 created_at（时间真源）；id 仅作确定性兜底
                order_by=(ActivityLog.created_at.desc(), ActivityLog.id.desc()),
            )
            .label("rn"),
        )
        .where(ActivityLog.task_id.in_(ids))
    )
    # 敏感隔离阶段 2：窗口函数**内层**收窄 —— 否则"每卡最新一条"先被敏感行占位，
    # 再在结果里过滤会让可见卡显示成"无动态"（把"取不到"说成"没有"的同族错误）。
    # 被隐藏的 task id 走"无行 ⇒ items[id]=null"，与"这张卡确实没有动态"不可区分
    # （对普通身份这正是要求：不能借本端点确认敏感卡存在）。
    if not is_privileged_request(request):
        ranked = ranked.where(visible_activity_clause())
    ranked = ranked.subquery()
    # ⚠️ 必须把实体**映射到子查询**（`aliased(Entity, subquery)`）：直接
    # `select(ActivityLog).select_from(ranked)` 会生成 activity_log × 子查询的**笛卡尔积**
    # （SQLAlchemy 会警告 cartesian product），行数一多结果就错。
    latest_alias = aliased(ActivityLog, ranked)
    rows = (await db.execute(select(latest_alias).where(ranked.c.rn == 1))).scalars().all()

    by_task = {r.task_id: activity_item(r) for r in rows if r.task_id}  # 脱敏口径与列表端点同源
    items = {tid: by_task.get(tid) for tid in ids}  # ★ 每个请求到的 id 都有键（值为 null 也算答案）
    no_activity = [tid for tid in ids if items[tid] is None]
    return {
        "items": items,
        "task_ids_requested": ids,
        "no_activity": no_activity,
        "requested": len(ids),
        "found": len(ids) - len(no_activity),
        "max_task_ids": ACTIVITY_LATEST_MAX_IDS,
    }

