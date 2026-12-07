import logging
from datetime import datetime
from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, Field
from sqlalchemy import select, func
from sqlalchemy.ext.asyncio import AsyncSession
from app.api.query_guard import reject_unknown_query
from app.api.tasks_ext import require_write_token
from app.config import settings
from app.constants import PAGE_SIZE_MAX
from app.database import get_db
from app.models.combo import Combo
from app.models.job import Job
from app.models.note import Note
from app.models.settings import ScheduleConfig
from app.schemas.combo import (
    AutoTriggerResponse,
    ComboResponse,
    ComboList,
    GenerateRequest,
    ComboUpdateRequest,
)
from app.engine.combiner import combine_with_llm, LLMNotConfiguredError
# 敏感隔离阶段 2（总卡 267e64a4）：组合读路径过滤（parent_ids → 父纸条的项目归属）。
from app.sensitivity import (
    WRITE_FORBIDDEN_DETAIL,
    hidden_combo_ref,
    is_privileged_request,
    require_write_visible,
    visible_child_clause,
    visible_combo_clause,
)
from app.engine.derived_data import content_hash
from app.services import demand_match
from app.services.jobs import ACTIVE_STATUSES, create_job

logger = logging.getLogger("tridea.combos")
router = APIRouter(prefix="/api/combos", tags=["combos"])


class DemandMatchRequest(BaseModel):
    """GET /api/search?q= 的**语义**版入参（卡 89a2aa68，老板初衷第 1~3 条）。

    刻意不做成响应模型 class：响应是**诊断性**的（覆盖率 / 口径自述 / 预算 / 候选逐条来源），
    字段会随检索实现演进；先以 dict 返回，避免 schema 先行把契约钉死在还没定型的形状上
    （本卡写域也不含 app/schemas/）。
    """

    #: 用户的**一句需求**，如「我想做个能自动整理会议纪要的工具」。
    #: 与 /api/search 的 q 同语义但不同机制：那边是关键词包含，这边是语义相似度。
    demand: str = Field(..., min_length=1, max_length=2000)

    limit: int = Field(demand_match.DEFAULT_LIMIT, ge=1, le=PAGE_SIZE_MAX)
    #: 弱阈值：低于它**不算命中**（=> no_match）。
    min_similarity: float = Field(demand_match.DEFAULT_MIN_SIMILARITY, ge=-1.0, le=1.0)
    #: 强阈值：低于它但高于弱阈值 => low_relevance（**相关度低，不是没找到**）。
    strong_similarity: float = Field(demand_match.DEFAULT_STRONG_SIMILARITY, ge=-1.0, le=1.0)
    #: 同一张纸条最多贡献几条候选（治「同一张纸条产出 5 个近义名」）。
    max_per_note: int = Field(demand_match.DEFAULT_MAX_PER_NOTE, ge=1, le=20)


@router.post("/demand")
async def match_demand_endpoint(
    data: DemandMatchRequest,
    db: AsyncSession = Depends(get_db),
    request: Request = None,
):
    """**按需求语义**从素材库检索候选方案（纯检索；不产出 combo、不调 chat）。

    ## 为什么是 POST 而不是 GET

    本路由**有意的路径**是 /api/combos/demand。若写成 GET，它会与下方
    GET /api/combos/{combo_id} **撞车**：FastAPI 按注册顺序匹配，{combo_id} 先注册
    就会把 "demand" 当成 combo id 吃掉、回一句 Combo not found 404 ——
    那是「看起来像功能没做，其实是路由遮蔽」。POST 下本 router 没有 {combo_id} 通配，
    不可能撞（与 main.py 里 spec_ingest 先于 ai 注册是同一类坑）。改用 GET 的话，
    **必须**把它注册到 get_combo 之前。

    ## 性质

    * **零写入**：不建 job、不改任何行 —— 故**不挂** require_write_token
      （配了 TRIDEA_TOKEN 时读操作不该 401，与 /api/search 同口径）；
    * **0 次 chat 调用**（响应 budget.chat_calls 是机械事实）：候选内容逐字来自
      combos.content，**不是 LLM 现编的**；每条候选带 combo_id，可 GET /api/combos/{id} 回读；
    * 只发 **1 次** embedding 调用（把需求编码成向量）。

    ## 状态语义（四值互斥；细节见 services/demand_match 的模块 docstring）

        matched       真匹配（有纸条 >= strong_similarity）
        low_relevance 找到了但相关度低（要人来判）—— **与 no_match 不是同一种**
        no_match      没找到（连 min_similarity 都没过）
        unavailable   检索**没跑成**（无 provider / 调用失败 / 索引为空 / 维度不符）

    ⚠️ **覆盖率如实标注**：coverage 里给「已覆盖 N/M 张活跃纸条」——
    现阶段只有**有向量**的纸条能被匹配到（本机 25/47），
    否则读者会把**覆盖不足**误读成**素材库里没有**。
    """
    return await demand_match.match_demand(
        db,
        data.demand,
        limit=data.limit,
        min_similarity=data.min_similarity,
        strong_similarity=data.strong_similarity,
        max_per_note=data.max_per_note,
        # 敏感隔离阶段 2：语义检索读的是 notes 向量 + combo 原文 ⇒ 与两个列表端点同收窄
        privileged=is_privileged_request(request),
    )


#: 本端点接受的 query 参数名（守卫见 query_guard；卡 d50be7be）。
_COMBOS_LIST_PARAMS = frozenset(
    {"page", "size", "min_level", "min_score", "combo_type", "category",
     "min_practicality", "score_version"}
)


@router.get("", response_model=ComboList)
async def list_combos(
    request: Request,
    page: int = 1,
    size: int = 50,
    min_level: int = 0,
    min_score: float = 0.0,
    combo_type: str = "",
    category: str = "",
    min_practicality: float = 0.0,
    score_version: int | None = None,
    db: AsyncSession = Depends(get_db),
):
    reject_unknown_query(request, _COMBOS_LIST_PARAMS, endpoint="GET /api/combos")
    privileged = is_privileged_request(request)
    visibility = visible_combo_clause(privileged=privileged)
    # 构建基础筛选条件
    conditions = [Combo.is_active == True]
    # 敏感隔离阶段 2：普通身份看不到派生自敏感纸条的组合（parent_ids → notes.project_id）。
    if not privileged:
        conditions.append(visibility)
    if min_level > 0:
        conditions.append(Combo.combo_level >= min_level)
    if min_score > 0:
        conditions.append(Combo.value_score >= min_score)
    if combo_type:
        conditions.append(Combo.combo_type == combo_type)
    if category:
        conditions.append(Combo.category == category)
    if min_practicality > 0:
        conditions.append(Combo.practicality_score >= min_practicality)
    if score_version is not None:
        conditions.append(Combo.score_version == score_version)

    # 全量分类统计（无条件：只算 is_active，不带任何筛选条件）。
    # 修复 S1：此前 counts 复用了带 category 等筛选的 conditions，导致前端筛选 chips
    # 被自身过滤污染（点「创意」后其余分类全显示 0）。筛选条件只应作用于列表与 total。
    count_conditions = [Combo.is_active == True]
    # 敏感隔离阶段 2：分类/类型计数也是"全库聚合" ⇒ 必须与列表同一收窄，
    # 否则计数差就是敏感组合条数的旁路。
    if not privileged:
        count_conditions.append(visibility)
    count_q = select(Combo.category, func.count()).where(*count_conditions).group_by(Combo.category)
    count_result = await db.execute(count_q)
    category_counts = {row[0] or 'practical': row[1] for row in count_result.all()}

    # 全量按 combo_type 统计（auto/manual），供前端标题展示全量计数而非当前页
    type_q = select(Combo.combo_type, func.count()).where(*count_conditions).group_by(Combo.combo_type)
    type_result = await db.execute(type_q)
    combo_type_counts = {row[0] or 'auto': row[1] for row in type_result.all()}

    total_q = select(func.count()).select_from(select(Combo).where(*conditions).subquery())
    total = await db.scalar(total_q)

    query = select(Combo).where(*conditions).order_by(Combo.created_at.desc())

    offset = (page - 1) * size
    query = query.offset(offset).limit(size)
    result = await db.execute(query)
    items = result.scalars().all()

    return ComboList(items=items, total=total or 0, category_counts=category_counts, combo_type_counts=combo_type_counts)


@router.get("/{combo_id}", response_model=ComboResponse)
async def get_combo(combo_id: str, db: AsyncSession = Depends(get_db), request: Request = None):
    combo = await db.get(Combo, combo_id)
    if not combo:
        raise HTTPException(status_code=404, detail="Combo not found")
    # 敏感隔离阶段 2：不可见 ⇒ 404，与"组合不存在"逐字相同。
    if await hidden_combo_ref(db, combo, request):
        raise HTTPException(status_code=404, detail="Combo not found")
    return combo


@router.post("/generate", response_model=ComboResponse, status_code=201,
             dependencies=[Depends(require_write_token)])
async def generate_combo(data: GenerateRequest, db: AsyncSession = Depends(get_db),
                         request: Request = None):
    parents: list = []
    for pid in data.parent_ids:
        # 先查 Note，再兑底 Combo——支持在已有组合上再融合（manual v3+ 路径）
        note = await db.get(Note, pid)
        if note and note.is_active:
            # 敏感隔离阶段 3 写闸（卡面 B 组）：父纸条隐藏 ⇒ 403 —— 本端点会把父内容
            # 交给 LLM 融合成**新组合**，不拦就等于让普通身份借"融合"读出隐藏内容。
            await require_write_visible(db, request, note=note)
            parents.append(note)
            continue
        combo = await db.get(Combo, pid)
        if combo and combo.is_active:
            # 父组合隐藏（传递闭包：任一祖先纸条属于隐藏项目）⇒ 403。
            if await hidden_combo_ref(db, combo, request):
                raise HTTPException(status_code=403, detail=WRITE_FORBIDDEN_DETAIL)
            parents.append(combo)

    if len(parents) < 2:
        raise HTTPException(status_code=400, detail="Need at least 2 active notes/combos to combine")

    try:
        result = await combine_with_llm(
            parents,
            manual_prompt=data.manual_prompt,
            chat_base_url=data.chat_base_url,
            chat_api_key=data.chat_api_key,
            chat_model=data.chat_model,
            fusion_mode=data.fusion_mode or "auto",
        )
    except LLMNotConfiguredError as exc:
        # 修复 S4：未配置 LLM（no_client）不是「评分无效」。与 auto 路径
        # （POST /combos/auto-trigger → 400 "LLM API key not configured"）取齐：
        # 统一 400 + 明确配置指引；422 只留给真正的「LLM 返回评分无效」。
        raise HTTPException(status_code=400, detail=f"未配置 LLM：{exc}") from exc
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=f"LLM 返回的组合评分无效: {exc}") from exc

    # level 只累加已有 Combo 的层级，Note 不贡献（Note 不是 combo）
    parent_levels = [getattr(p, "combo_level", 0) for p in parents if isinstance(p, Combo)]
    combo_level = (max(parent_levels) if parent_levels else 0) + 1
    combo = Combo(
        content=result["content"],
        content_en=result.get("content_en", ""),
        parent_ids=[str(p.id) for p in parents],
        combo_level=combo_level,
        value_score=result.get("value_score", 0.5),
        combo_type="manual",
        source=result.get("source", "llm"),
        category=result.get("category", "practical"),
        practicality_score=result.get("practicality_score", 0.5),
        tags=result.get("tags", []),
        score_breakdown=result.get("score_breakdown", {}),
        score_version=2,
        rescore_status="success",
        rescored_at=datetime.utcnow(),
    )
    db.add(combo)
    await db.commit()
    await db.refresh(combo)
    return combo


@router.post("/auto-trigger", response_model=AutoTriggerResponse, status_code=202,
             dependencies=[Depends(require_write_token)])
async def trigger_auto_combo(db: AsyncSession = Depends(get_db)):
    """Batch-enqueue auto_combo jobs for the most recent ready notes.

    Does not run the LLM: it only queues durable auto_combo jobs that the job
    worker executes. The chat provider comes from the system ScheduleConfig
    (falling back to global settings); a missing chat_api_key
    keeps the previous 400 behavior.
    """
    config = await db.scalar(select(ScheduleConfig).limit(1))
    chat_api_key = ((config.chat_api_key or "") if config else "") or settings.OPENAI_API_KEY or ""
    if not chat_api_key:
        raise HTTPException(status_code=400, detail="LLM API key not configured")
    chat_base_url = ((config.chat_base_url or "") if config else "") or settings.OPENAI_BASE_URL
    chat_model = ((config.chat_model or "") if config else "") or settings.OPENAI_MODEL

    result = await db.execute(
        select(Note).where(
            Note.is_active == True,
            Note.embedding_status == "ready",
            Note.embedding.isnot(None),
            # 敏感隔离阶段 3（C 组同一条纪律）：身份无关生成器**无条件**排除隐藏项目纸条 ——
            # 本端点没有调用者身份（只挂写令牌），若对隐藏纸条入队，后续 auto_combo 会以
            # 隐藏内容为父产出新组合；虽然派生组合会被闭包隐藏，但没必要让后台读隐藏内容。
            visible_child_clause(Note),
        ).order_by(Note.created_at.desc()).limit(20)
    )
    notes = result.scalars().all()

    job_ids: list[str] = []
    queued = 0
    for note in notes:
        expected_hash = note.embedding_content_hash or content_hash(note.content)
        dedup_key = f"combo:{note.id}:{expected_hash[:32]}"
        existing = await db.scalar(
            select(Job.id).where(
                Job.job_type == "auto_combo",
                Job.dedup_key == dedup_key,
                Job.status.in_(ACTIVE_STATUSES),
            ).limit(1)
        )
        if existing:
            job_ids.append(existing)
            continue
        job = await create_job(
            db,
            job_type="auto_combo",
            payload={
                "note_id": note.id,
                "expected_hash": expected_hash,
                "chat_base_url": chat_base_url,
                "chat_api_key": chat_api_key,
                "chat_model": chat_model,
                "auto_combo_similarity_threshold": None,
                "auto_combo_dedup_threshold": None,
                "auto_combo_top_k": None,
                "auto_combo_value_threshold": None,
                "auto_combo_max_per_note": None,
            },
            dedup_key=dedup_key,
            max_attempts=2,
        )
        job_ids.append(job.id)
        queued += 1

    if not notes:
        return AutoTriggerResponse(message="No notes with embeddings found", queued=0, job_ids=[])
    return AutoTriggerResponse(
        message=f"Auto-combo queued for {len(notes)} notes",
        queued=queued,
        job_ids=job_ids,
    )


@router.patch("/{combo_id}", response_model=ComboResponse, dependencies=[Depends(require_write_token)])
async def update_combo(
    combo_id: str,
    data: ComboUpdateRequest,
    db: AsyncSession = Depends(get_db),
    request: Request = None,
):
    combo = await db.get(Combo, combo_id)
    if not combo:
        raise HTTPException(status_code=404, detail="Combo not found")
    # 敏感隔离阶段 3 写闸：隐藏组合 ⇒ 403（读侧 404）。
    if await hidden_combo_ref(db, combo, request):
        raise HTTPException(status_code=403, detail=WRITE_FORBIDDEN_DETAIL)
    if data.content_en is not None:
        combo.content_en = data.content_en
    if data.category is not None:
        combo.category = data.category
    if data.practicality_score is not None:
        combo.practicality_score = data.practicality_score
    if data.tags is not None:
        combo.tags = data.tags
    if data.score_breakdown is not None:
        combo.score_breakdown = data.score_breakdown
    await db.commit()
    await db.refresh(combo)
    return combo
