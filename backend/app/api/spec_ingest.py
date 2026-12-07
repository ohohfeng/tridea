"""P2-2: spec 需求包（reqpack）+ agent 回灌（ingest）—— 方案生产主路径的 API 面（§5.5.3 修订版）。

reqpack：tridea 出需求包 = Combo 原料 + 项目档案 + 验收标准（章节模板 + 校验阈值）。
         agent 拿包自助生成，tridea 不关心它用什么模型。
ingest： agent 生成完回灌入库。**服务端校验不过拒收（422）**——结构字段 + 章节白名单
         + tech_stack 真实性核验。--by 必须 agent:<name>（人写方案走 UI/兜底，不走此口）。

两条入库路径：
- POST /api/ai/specs/ingest            → 新建（可选 from_combo 建谱系）
- PUT  /api/ai/specs/{id}/ingest       → 覆写已有 spec（新建版本 parent_spec_id 链）
"""

import json
import logging
import os
import time
from datetime import datetime, timezone
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, ConfigDict, field_validator
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.query_guard import reject_unknown_query
from app.ai.coder import sanitize_doc_name
from app.schemas.insight import actor_name_error
from app.ai.searcher import normalize_registry
from app.config import settings
from app.constants import SPEC_STATUS_DEFAULT, PAGE_SIZE_MAX
from app.database import get_db
# 敏感隔离阶段 2（总卡 267e64a4）：reqpack 读路径过滤（项目 + 组合两条归属链）。
from app.sensitivity import (
    WRITE_FORBIDDEN_DETAIL,
    hidden_combo_ref,
    hidden_from_request,
    is_privileged_request,
    require_write_visible,
)
from app.models.app_spec import AppSpec
from app.models.combo import Combo
from app.models.note import Note
from app.models.project import Project
from app.api.tasks_ext import require_write_token, _actor_or_fallback, _resolve_write_actor
from app.schemas.app_spec import AppSpecResponse
from app.services.activity import record_activity, sanitize_note
from app.services.spec_generation import (
    load_project_context,
    locked_project_detail,
    project_context_dict,
)
from app.services.spec_validation import (
    REQUIRED_SECTIONS,
    OPTIONAL_SECTIONS,
    SPEC_MARKDOWN_MIN_CHARS,
    SPEC_MARKDOWN_MAX_CHARS,
    TECH_VERIFY_MIN_RATIO,
    validate_spec_with_online_check,
)

logger = logging.getLogger("tridea.spec_ingest")
router = APIRouter(prefix="/api/ai/specs", tags=["spec-ingest"])


# ---------------------------------------------------------------------------
# reqpack
# ---------------------------------------------------------------------------

def _spec_template_markdown() -> str:
    """给 agent 的章节模板（与内置兜底 prompt 同源，coder.py:84-92）。"""
    lines = ["# <方案名>", ""]
    for zh, en in REQUIRED_SECTIONS:
        lines.append(f"## {zh} ({en})")
        lines.append("")
    return "\n".join(lines)


def build_reqpack(combo: Combo | None, project: Project | None, prompt: str) -> dict:
    """需求包组装：原料 + 上下文 + 验收标准。薄模板，不含生成逻辑（§5.5.3 维护单点）。"""
    acceptance = {
        "required_sections": [zh for zh, _ in REQUIRED_SECTIONS],
        "optional_sections": [zh for zh, _ in OPTIONAL_SECTIONS],
        "markdown_min_chars": SPEC_MARKDOWN_MIN_CHARS,
        "markdown_max_chars": SPEC_MARKDOWN_MAX_CHARS,
        "tech_stack_format": [{"name": "fastapi", "registry": "pypi"}],
        "registries": ["npm", "pypi", "crates", "hf", "go", "maven", "rubygems", "builtin"],
        "tech_verify_min_ratio": TECH_VERIFY_MIN_RATIO,
        "language": "中文（代码与技术名词除外）",
    }
    return {
        "version": 1,
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "prompt": prompt,
        "combo": (
            {
                "id": combo.id,
                "content": combo.content,
                "content_en": combo.content_en,
                "value_score": combo.value_score,
                "practicality_score": combo.practicality_score,
                "category": combo.category,
                "tags": combo.tags,
            }
            if combo
            else None
        ),
        "project": project_context_dict(project),
        "acceptance": acceptance,
        "template": _spec_template_markdown(),
        "writeback": {
            "new": "tridea spec create --markdown ./spec.md --from-combo <combo_id> --project <project_id> --by agent:<name>",
            "update": "tridea spec write <spec_id> --markdown ./spec.md --project <project_id> --by agent:<name>",
        },
    }


class ReqpackResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)


#: 本端点接受的 query 参数名（守卫见 query_guard；卡 d50be7be）。
_REQPACK_PARAMS = frozenset({"combo_id", "project_id", "prompt"})


@router.get("/reqpack")
async def get_reqpack(
    request: Request,
    combo_id: str | None = None,
    project_id: str | None = None,
    prompt: str = "",
    db: AsyncSession = Depends(get_db),
):
    """出需求包。combo/project 至少给一个；prompt 为人写的一句话需求（可选）。"""
    reject_unknown_query(request, _REQPACK_PARAMS, endpoint="GET /api/ai/specs/reqpack")
    combo = await db.get(Combo, combo_id) if combo_id else None
    project = await db.get(Project, project_id) if project_id else None
    if combo_id and not combo:
        raise HTTPException(status_code=404, detail="Combo not found")
    # T-48c：未知归属目标统一为 400「target project not found」，与 recommend / ingest /
    # regenerate 三处逐字对齐（agent 侧只需认一种码与一种文案）。原为 404「Project not found」。
    if project_id and not project:
        raise HTTPException(status_code=400, detail="target project not found")
    # 敏感隔离阶段 2（总卡 267e64a4）：**不可见 = 不存在** —— 敏感项目对普通身份回
    # 与"未知项目"逐字相同的 400；派生自敏感纸条的组合回与"未知组合"相同的 404。
    # ⚠️ 必须排在下方"加锁 409"**之前**：409 文案里带项目名，会泄漏敏感项目存在/名称。
    if project is not None and project.sensitive and not is_privileged_request(request):
        raise HTTPException(status_code=400, detail="target project not found")
    if combo is not None and await hidden_combo_ref(db, combo, request):
        raise HTTPException(status_code=404, detail="Combo not found")
    # T-48b R3：加锁项目不接受任何建议 —— reqpack 是生成链路第一环，提前 409，
    # 不让 agent 白跑一整轮 LLM 才在 ingest 吃 409。文案与锁语义一致。
    if project is not None and project.is_locked:
        raise HTTPException(status_code=409, detail=locked_project_detail(project.name))
    if not combo and not project:
        raise HTTPException(
            status_code=422,
            detail="reqpack needs at least one of combo_id / project_id as material",
        )
    pack = build_reqpack(combo, project, sanitize_note(prompt))
    await record_activity(
        db,
        actor="human",
        action="reqpack_issued",
        note=f"combo={combo_id or '-'} project={project_id or '-'}",
        detail={"endpoint": "GET /api/ai/specs/reqpack", "combo_id": combo_id,
                "project_id": project_id},
    )
    await db.commit()
    return pack


# ---------------------------------------------------------------------------
# ingest 回灌
# ---------------------------------------------------------------------------

class SpecIngestBody(BaseModel):
    name: str
    spec_markdown: str
    feasibility: Optional[float] = None
    tech_stack: list = []
    by: str  # 必须 agent:<name>
    from_combo: Optional[str] = None   # 新建时的谱系来源
    prompt: str = ""                    # 最初的人的需求（存 user_prompt）
    role: str = "architect"
    # T-48（P4-1）：归属项目（agent 回灌主路径的归属入口）。加锁项目 409 拒绝。
    project_id: Optional[str] = None

    @field_validator("by")
    @classmethod
    def _by_must_be_agent(cls, v: str) -> str:
        """`by` 是 spec ingest 的**身份通道**（`_resolve_ingest_actor` 用它写 activity.actor）。

        E86 时这里**故意只查形态不查字符集**（`validate_explicit=False`，为了"行为零变化"），
        结果是：`agent:x;DROP--` 与超长值能过 → 详见卡 `539e61cc` / `c3700337`。
        现在**收紧为与其它身份通道同一套判据**（`actor_name_error`），依据两条：
          ① 与 `by`/checked_by/claim/writer/X-Actor/work.by 等**同概念同值域** ——
             不收紧就又是一个"同一概念在 N 个入口只挂 M 处判据"的漏口（本仓已 6+ 次）；
          ② **收紧前普查过存量**：全库 `activity_log.actor` 里 agent: 形态的长值/特殊字符**为 0**
             （仅有的两条非常规值是裸 `hermes` 12 行与 `env:vm2` 1 行，**都不走这个端点**）
             ⇒ 收紧**不会误伤任何存量**。
        """
        v = (v or "").strip()
        if not v.startswith("agent:"):
            raise ValueError("by must be agent:<name> (spec ingest is the agent main path)")
        err = actor_name_error(v)
        if err:
            raise ValueError(f"by 不合规：{err}")
        return v


class SpecIngestResponse(BaseModel):
    id: str
    name: str
    status: str
    warnings: list[str]
    tech_report: dict


def _checkable_summary(report: dict) -> dict:
    """落库用的 tech_report 瘦身（details 全量只进 activity detail，不进 spec 行）。"""
    return {
        "total": report.get("total", 0),
        "checkable": report.get("checkable", 0),
        "verified": report.get("verified"),
        "ratio": report.get("ratio"),
    }


def _write_spec_markdown(name: str, markdown: str) -> Optional[str]:
    """agent ingest 产物落磁盘副本（S9：与 LLM 路径 coder.py 同目录同命名规则，
    保证「App Spec Markdown 写入 generated/」的描述对 agent 主路径同样成立）。

    磁盘写失败降级为 None：ingest 是 agent 生产主路径，不因文件系统问题 500 拒收，
    doc_path 留空（删除逻辑对空 doc_path 已安全）。"""
    try:
        _stamp = datetime.now(timezone.utc).strftime("%Y%m%d_%H%M%S")
        _stem = sanitize_doc_name(name or "app")
        doc_path = os.path.join(settings.DOCS_OUTPUT_DIR, f"{_stamp}_{_stem}.md")
        os.makedirs(settings.DOCS_OUTPUT_DIR, exist_ok=True)
        with open(doc_path, "w", encoding="utf-8") as f:
            f.write(markdown)
        return doc_path
    except OSError:
        logger.exception("ingest spec markdown write failed (doc_path left empty)")
        return None


# ---------------------------------------------------------------------------
# E85/卡 188355aa：**身份解析的唯一出处**（修前两处 `token_actor` 是死声明）
#
# 修前实测（E46 报告 §0 与本次复核一致）：两个写端点声明
# `token_actor: str = Depends(require_write_token)`，但函数体**零引用**，
# `_ingest` 直接 `actor = body.by`。这正是本仓反复消灭的"声明了却没人消费"形态 ——
# 读代码的人会以为 token 身份已经进了账本，实际没有。
#
# 修法沿用 `task-76` 在 `tasks_ext.py` 立下的**同一口径**（那里已审过、且是唯一实现）：
#   显式 body `by` > 写鉴权依赖给出的 actor > `human`。
# ⚠️ **今天零行为变化**：`SpecIngestBody.by` 是**必填**，所以走的分支恒为"显式 by"；
#    且 `require_write_token` 两个分支都返回 `human`（见其 docstring 的如实说明）。
#    意义与 tasks_ext 那四处一致：**将来 token 真携带身份时，这里会自动跟上**，
#    而不是又留一处"看着接好了、其实是死代码"。
# ---------------------------------------------------------------------------
def _resolve_ingest_actor(body: SpecIngestBody, actor_from_token: str | None) -> str:
    """ingest 的身份解析（与 `tasks_ext._resolve_write_actor` 同源，不另立第二套判据）。

    ⚠️ `validate_explicit=False` 是**必须的**，不是随手关掉的开关（E85 独立复核实测抓到）：
    修前这里是 `actor = body.by`（**原始串，不复核**）。而 `SpecIngestBody.by` 自带的
    `field_validator` 只查 `agent:` 前缀与 \r\n\x00，**没有长度上界**；
    `tasks_ext._validate_actor` 却会在 `len > 100` 时 422 —— 直接复用默认参数会**凭空多出**
    一个 `len(by) ∈ [101, …] → 422` 的新行为（复核者实测精确边界：99/100 无差异，101/102 分歧）。
    本卡的目标是"把声明接上、**行为一字不变**"，所以这里关掉那道额外校验；
    `by` 的合法性仍由 schema 层原有校验器保证（判据没有变松）。
    """
    actor, _by_explicit = _resolve_write_actor(body, actor_from_token, validate_explicit=False)
    return actor


@router.post("/ingest", response_model=SpecIngestResponse, status_code=201)
async def ingest_spec(
    body: SpecIngestBody,
    db: AsyncSession = Depends(get_db),
    token_actor: str = Depends(require_write_token),
    request: Request = None,
):
    # 敏感隔离阶段 3 写闸：入口先挡归属（最终生效归属在 `_ingest` 里再核一次，
    # 因为覆写分支可能"请求不带 project_id 但保留隐藏归属"）。
    await require_write_visible(db, request, project_id=body.project_id)
    return await _ingest(db, body, from_spec=None, actor_from_token=token_actor,
                         request=request)


@router.put("/{spec_id}/ingest", response_model=SpecIngestResponse)
async def ingest_spec_update(
    spec_id: str,
    body: SpecIngestBody,
    db: AsyncSession = Depends(get_db),
    token_actor: str = Depends(require_write_token),
    request: Request = None,
):
    spec = await db.get(AppSpec, spec_id)
    if not spec:
        raise HTTPException(status_code=404, detail="Spec not found")
    # 敏感隔离阶段 3 写闸：覆写目标隐藏 ⇒ 403（授权覆写的第一个判据，在这里显式可见）。
    if await hidden_from_request(db, spec.project_id, request):
        raise HTTPException(status_code=403, detail=WRITE_FORBIDDEN_DETAIL)
    return await _ingest(db, body, from_spec=spec, actor_from_token=token_actor,
                         request=request)


async def _ingest(db: AsyncSession, body: SpecIngestBody, *, from_spec: AppSpec | None,
                  actor_from_token: str | None = None, request: Request = None):
    started = time.perf_counter()
    # E85/卡 188355aa：身份不再由本函数自己从 body 取（那样上面两处声明就是死的），
    # 而是走与 tasks_ext 同源的解析：显式 by 优先，否则用鉴权依赖给的 actor，最后兜 human。
    actor = _resolve_ingest_actor(body, actor_from_token)

    # T-48b R2：校验「最终生效的归属」而非仅「请求显式带的归属」。
    # 覆写分支不带 project_id 时会保留原归属，若只校验 body.project_id 则
    # 对「已绑加锁项目」的覆写可绕过锁。故 effective = 新绑定优先，否则保留的旧绑定。
    effective_project_id = body.project_id or (from_spec.project_id if from_spec is not None else None)
    # 敏感隔离阶段 3 写闸：覆写目标本身隐藏 ⇒ 403（即便请求想把归属改成普通项目）；
    # 最终生效归属指向隐藏项目 ⇒ 403（与 tasks/notes 的归属写入同一条判据）。
    if from_spec is not None and await hidden_from_request(db, from_spec.project_id, request):
        raise HTTPException(status_code=403, detail=WRITE_FORBIDDEN_DETAIL)
    await require_write_visible(db, request, project_id=effective_project_id)
    if effective_project_id:
        await load_project_context(db, effective_project_id)

    # 服务端校验（§11 #7：不过拒收）
    result = await validate_spec_with_online_check(
        name=body.name,
        spec_markdown=body.spec_markdown,
        feasibility=body.feasibility,
        tech_stack=body.tech_stack,
    )
    if not result.ok:
        await record_activity(
            db,
            actor=actor,
            action="spec_ingest_rejected",
            task_id=None,
            note="; ".join(result.errors)[:500],
            detail={"endpoint": "spec ingest", "errors": result.errors[:10],
                    "markdown_chars": len(body.spec_markdown)},
        )
        await db.commit()
        raise HTTPException(
            status_code=422,
            detail={"message": "spec validation failed", "errors": result.errors},
        )

    combo_id = body.from_combo
    if combo_id:
        combo = await db.get(Combo, combo_id)
        if not combo:
            raise HTTPException(status_code=404, detail=f"Combo {combo_id} not found")
        # 敏感隔离阶段 3 写闸：从隐藏组合派生方案 ⇒ 403（reqpack 会把组合内容当依据）。
        if await hidden_combo_ref(db, combo, request):
            raise HTTPException(status_code=403, detail=WRITE_FORBIDDEN_DETAIL)

    tech_summary = _checkable_summary(result.tech_report)
    warnings = list(result.warnings)
    _WRITE_WARN = "markdown file write failed; no disk copy under generated/ (spec row saved without doc_path)"

    if from_spec is not None:
        # 覆写为新一轮：旧记录保留原内容不动？不——方案定的是版本链：
        # ingest-update 把旧版本内容 snapshot 进 attempt_history，主体更新。
        history = from_spec.attempt_history or []
        history.append({
            "spec_markdown": from_spec.spec_markdown,
            "feasibility_score": from_spec.feasibility_score,
            "updated_at": datetime.now(timezone.utc).isoformat(),
            "by": actor,
        })
        from_spec.spec_markdown = body.spec_markdown
        from_spec.name = body.name
        if body.feasibility is not None:
            from_spec.feasibility_score = body.feasibility
        from_spec.attempt_count = (from_spec.attempt_count or 1) + 1
        from_spec.attempt_history = history[-20:]  # 滚动保留最近 20 版
        # 卡 2a942477 / A7（本批**第二个**硬编码 `"done"`，是测试把我抓回来的）：
        # ingest-**update** 路径同样写 `"done"`，而 `done` 不在任何展示词表里。
        # 语义上这条是"重新校验通过后的成品" ⇒ 与 create 路径同值（`verified`）。
        # ⚠️ 它不是 `superseded`：`superseded` 表示"被新版替代"，而这里**自己就是新版**
        #   （旧内容已 snapshot 进 `attempt_history`）。
        # 实测：`superseded` 在全仓**没有任何写入方** ⇒ 那 5 条是存量（故不回填）。
        from_spec.status = SPEC_STATUS_DEFAULT
        # T-48：覆写时若带归属则改绑（未带则保持原有归属不变）
        if body.project_id:
            from_spec.project_id = body.project_id
        # S9：磁盘副本同步为最新版（历史 agent 数据 doc_path 为空则补建新路径；
        # 磁盘写失败降级为保留原 doc_path 不动）
        written = _write_spec_markdown(body.name, body.spec_markdown)
        if written:
            from_spec.doc_path = written
        elif not from_spec.doc_path:
            warnings.append(_WRITE_WARN)
        spec = from_spec
        action = "spec_ingest_update"
    else:
        new_doc_path = _write_spec_markdown(body.name, body.spec_markdown)
        if not new_doc_path:
            warnings.append(_WRITE_WARN)
        spec = AppSpec(
            name=body.name,
            spec_markdown=body.spec_markdown,
            combo_id=combo_id,
            feasibility_score=body.feasibility if body.feasibility is not None else 0.0,
            user_prompt=body.prompt,
            role=body.role,
            project_id=body.project_id,
            # 卡 2a942477 / A7：原为**硬编码 `"done"`** —— 而 `done` 不在任何展示词表里
            # （前端 `statusLabel()` 只认 verified/draft/needs_revision/superseded，
            #  default 分支会**原样显示英文**）。且该路径生产从未走过（实测 0 条 `done`）。
            # 现统一到常量单一来源。
            status=SPEC_STATUS_DEFAULT,
            doc_path=new_doc_path,
        )
        db.add(spec)
        action = "spec_ingest_create"

    await db.flush()

    await record_activity(
        db,
        task_id=None,
        actor=actor,
        action=action,
        note=sanitize_note(body.name),
        detail={
            "endpoint": "spec ingest",
            "spec_id": spec.id,
            "markdown_chars": len(body.spec_markdown),
            "tech_report": result.tech_report,
            "duration_ms": round((time.perf_counter() - started) * 1000, 1),
        },
    )
    await db.commit()
    await db.refresh(spec)
    return SpecIngestResponse(
        id=spec.id,
        name=spec.name,
        status=spec.status,
        warnings=warnings,
        tech_report=tech_summary,
    )
