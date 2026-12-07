import logging
from datetime import datetime
from fastapi import APIRouter, Depends, HTTPException, Request
from sqlalchemy import select, func
from sqlalchemy.ext.asyncio import AsyncSession
from app.api.query_guard import reject_unknown_query
from app.api.tasks_ext import require_write_token
from app.services.lease_gate import _actor_from, require_lease_for
from app.constants import PAGE_SIZE_MAX, PRIORITY_MAX, PRIORITY_MIN
from app.database import get_db
from app.models.note import Note
from app.models.project import Project
from app.models.settings import ScheduleConfig
from app.schemas.insight import is_valid_actor
from app.schemas.note import (
    NOTE_KINDS,
    NOTE_STATUSES,
    NoteCreate,
    NoteJudgeBody,
    NoteJudgeResult,
    NoteJudgeSkipped,
    NoteList,
    NoteResponse,
    NoteUpdate,
)
from app.engine.derived_data import content_hash, invalidate_combos_for_parent
from app.services.activity import record_activity
from app.services.jobs import create_job
# 敏感隔离阶段 2（总卡 267e64a4）：纸条读路径过滤。
from app.sensitivity import (
    WRITE_FORBIDDEN_DETAIL,
    hidden_from_request,
    is_privileged_request,
    require_write_visible,
    visible_child_clause,
)

logger = logging.getLogger("tridea.notes")
router = APIRouter(prefix="/api/notes", tags=["notes"])


async def _auto_fanout_enabled(db: AsyncSession) -> bool:
    """读 `ScheduleConfig.auto_fanout_enabled`；无配置行时按"关"处理（安全默认）。

    v4 §0 决策 5 要求 auto-combo/backfill 自动扇出**默认关闭**。
    """
    result = await db.execute(select(ScheduleConfig).limit(1))
    config = result.scalar_one_or_none()
    return bool(config.auto_fanout_enabled) if config else False


def _embedding_job_payload(note_id: str, expected_hash: str, data, fanout: bool) -> dict:
    """Build the note_embedding job payload.

    Carries the note_id + expected content hash for idempotency, the embed
    provider config, and the Combo config a later auto_combo chain will need.

    trigger_followups 由调用方按 `ScheduleConfig.auto_fanout_enabled` 决定
    （v4 §0 决策 5：默认关闭）。关闭时本便签只算自己的 embedding，
    不再顺手派发 embedding_backfill + auto_combo —— 这正是此前组合无限膨胀的源头。
    注意：关的是"自动扇出"，不影响手动 combo 与手动 backfill 接口。
    """
    return {
        "note_id": note_id,
        "expected_hash": expected_hash,
        "trigger_followups": fanout,
        "embed_base_url": data.embed_base_url or "",
        "embed_api_key": data.embed_api_key or "",
        "embed_model": data.embed_model or "",
        "chat_base_url": data.chat_base_url or "",
        "chat_api_key": data.chat_api_key or "",
        "chat_model": data.chat_model or "",
        "auto_combo_similarity_threshold": data.auto_combo_similarity_threshold,
        "auto_combo_dedup_threshold": data.auto_combo_dedup_threshold,
        "auto_combo_top_k": data.auto_combo_top_k,
        "auto_combo_value_threshold": data.auto_combo_value_threshold,
        "auto_combo_max_per_note": data.auto_combo_max_per_note,
    }


# ── T-52 纸条归属 ────────────────────────────────────────────────────
# 归属判定由 agent 在既有轮次里完成（不建判定服务、不调 LLM）；
# 本模块只提供"能把结论写回去"的字段与端点。
T52_ATTR_FIELDS = ("project_id", "priority", "judge_confidence", "judged_by", "judged_at")

# 归属置信度阈值：误报比漏报更严重 —— 错归属会污染项目视图且无人复核，
# 留空归属最坏只是"待判断"。只对「本次真要写」的 confidence 生效
# （None 视为人工判断/无置信度场景，不参与阈值）。
JUDGE_MIN_CONFIDENCE = 0.75


def _apply_note_attribution(note: Note, update_data: dict, force: bool) -> bool:
    """把 PATCH 里的 T-52 归属键写入 note；返回本请求是否写过归属键。

    刻意与 {content, author, tags} 分开处理：归属是元数据，不能进 content_changed 分支
    （那会清 embedding 并派 embedding job）。
    """
    provided = [key for key in T52_ATTR_FIELDS if key in update_data]
    if not provided:
        return False

    # actor 白名单（human | agent:<name>）：与 insights 的 writer/by 共用同一判据
    if "judged_by" in provided and not is_valid_actor(update_data["judged_by"]):
        raise HTTPException(status_code=422, detail="judged_by must be 'human' or 'agent:<name>'")
    if "priority" in provided:
        p = update_data["priority"]
        if p is not None and not PRIORITY_MIN <= p <= PRIORITY_MAX:
            raise HTTPException(
                status_code=422,
                detail=f"priority must be between {PRIORITY_MIN} and {PRIORITY_MAX}",
            )

    # 已有归属的守护：project_id/priority 是"结论"，改写需 force=true 且 judged_by=human。
    # 判据是「值真的变了」而非「键出现了」——重复提交同一结论不算改写，不该被拦。
    # 校验全部前置：任何一条不通过都在写库之前抛错，失败请求绝不半途改库。
    rewrite = any(
        update_data[key] is not None and update_data[key] != getattr(note, key)
        for key in ("project_id", "priority")
        if key in provided
    )
    # 单独改 judged_by 也算改写：归属的「谁定的」是归属记录的一部分，
    # 不能让 agent 把人定的结论改署到自己名下（重复提交同一署名不算改写）。
    if "judged_by" in provided and update_data["judged_by"] != note.judged_by:
        rewrite = True
    # 已判断过就受保护（judged_by 有值），含「判为独立想法」这种没有 project_id 的结论；
    # 只看 project_id 会留下漏洞：agent 能反复改写一张已判为独立想法的纸条。
    if rewrite and (note.judged_by or note.project_id):
        if not force:
            raise HTTPException(
                status_code=409,
                detail=(
                    f"纸条归属已由 {note.judged_by or 'unknown'} 确定；"
                    "改写需 force=true 且 judged_by=human"
                ),
            )
        if update_data.get("judged_by") != "human":
            raise HTTPException(status_code=422, detail="force requires judged_by=human")

    for key in provided:
        setattr(note, key, update_data[key])
    # 任一归属键落库即刷新留痕时间（本模块统一用 naive utcnow，与模型默认值同风格）
    note.judged_at = datetime.utcnow()
    return True


@router.post("", response_model=NoteResponse, status_code=201, dependencies=[Depends(require_write_token)])
async def create_note(
    data: NoteCreate,
    db: AsyncSession = Depends(get_db),
    request: Request = None,
):
    # 敏感隔离阶段 3 写闸：归属隐藏项目 ⇒ 403（与任务域 `_ensure_project` 同一判据；
    # 读侧 404 / 写侧 403 的既定不对称）。
    await require_write_visible(db, request, project_id=data.project_id)
    initial_hash = content_hash(data.content)
    note = Note(
        content=data.content,
        author=data.author,
        tags=data.tags,
        # WS-T1：issue 身份与状态。缺省 kind='note' / status=None ⇒ 与存量逐字同形
        # （这次改动**不许**让"普通投纸条"多一个必填项 —— 那是破坏进料口）。
        kind=data.kind,
        status=data.status,
        embedding_status="pending" if data.embed_api_key else "missing",
        embedding_content_hash=initial_hash,
    )
    # WS-T1：kind='issue' 时 project_id 必填（schema 已 422；这里再取一次 uuid）
    if data.project_id:
        note.project_id = data.project_id
    db.add(note)
    await db.flush()

    if data.embed_api_key:
        await create_job(
            db,
            job_type="note_embedding",
            payload=_embedding_job_payload(note.id, initial_hash, data, await _auto_fanout_enabled(db)),
            dedup_key=f"note:{note.id}:{initial_hash[:32]}",
            max_attempts=2,
        )
    else:
        await db.commit()
    await db.refresh(note)
    return note


#: 本端点接受的 query 参数名（守卫见 query_guard；卡 d50be7be）。
#: WS-T1 加 `kind` / `status`（候选 G 的读面：issue 从"猜正文/撞 tag"变成等值筛选）。
#: 2026-10-26（卡 44468b86）加 `status_in`：CSV 多值筛（未修 = open,working 一次取全）。
_NOTES_LIST_PARAMS = frozenset(
    {"page", "size", "active_only", "unjudged", "project", "kind", "status", "status_in", "id_prefix"}
)

#: `GET /api/notes/summary`（WS-T1）接受的 query 参数 —— 与函数签名逐字一致。
#: 不挂守卫的后果：`?kindd=issue` 被静默忽略 ⇒ 按缺省 kind 聚合一整库，
#: 前端拿到一份"看起来完全正常的错数据"（本仓反复消灭的形态）。
_NOTES_SUMMARY_PARAMS = frozenset({"kind", "project"})


def _escape_like(s: str) -> str:
    """LIKE 字面量化：`\\` `%` `_` 一律转义。

    与 `api/tasks.py::_parse_source_prefix` 同一纪律 —— 前缀里的 `_` 是通配符，
    不转义的话 `cc_54856` 会匹配到 `cc554856`，**看起来"找到了"其实匹配错了行**。
    """
    return s.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def _parse_status_in(raw: str | None) -> list[str]:
    """CSV 多状态 → 去重排序列表；空/非法 ⇒ 422（不静默返全量）。

    2026-10-26（卡 44468b86）：墙的「问题（未修）」要同时取 open+working，
    「问题（已修）」要同时取 fixed+wontfix —— 单值 `status` 做不到，后端加这个多值筛。
    """
    if raw is None:
        return []
    parts = [p.strip() for p in str(raw).split(",") if p.strip()]
    if not parts:
        raise HTTPException(
            status_code=422,
            detail=f"status_in 不能为空；合法值 {list(NOTE_STATUSES)}",
        )
    bad = [p for p in parts if p not in NOTE_STATUSES]
    if bad:
        raise HTTPException(
            status_code=422,
            detail=f"status_in 含未登记值 {bad}；合法值 {list(NOTE_STATUSES)}",
        )
    return sorted(set(parts))


@router.get("", response_model=NoteList)
async def list_notes(
    request: Request,
    page: int = 1,
    size: int = 50,
    active_only: bool = True,
    unjudged: bool = False,
    project: str | None = None,
    kind: str | None = None,
    status: str | None = None,
    status_in: str | None = None,
    id_prefix: str | None = None,
    db: AsyncSession = Depends(get_db),
):
    """纸条列表。

    unjudged=True 只看**没被判断过**的纸条（judged_by IS NULL）—— 既含从未判断的，也含
    判断过但没给项目的；反过来，判为「独立想法」（有 judged_by/judged_at、project_id 仍空）
    的纸条已经判过，不再计入，否则未判计数永远归不了零。project=<id> 只看某项目的纸条。
    过滤条件必须同时参与 total 计算 —— 否则分页总数与实际条目不一致（会出空页）。

    WS-T1（候选 G 读面）：`kind` = note|issue 等值筛；`status` = open|working|fixed|wontfix 等值筛。
    两者与 project 同时给出时为 **AND**（各自收窄，不是并集）⇒ `?kind=issue&status=open&project=<id>`
    就是老板要的「这个项目还有哪些没修的 issue」。未登记值 ⇒ **422**（不静默返全量）。

    2026-10-26（卡 44468b86）：`status_in` = 逗号分隔多值筛（如 `open,working`）。
    与 `status` / `kind` / `project` 同时给出仍为 AND；空串或未登记值 ⇒ 422。
    存在的理由：墙的「未修」必须同时含 open+working、「已修」必须同时含 fixed+wontfix，
    单值 status 会让其中一类静默消失。
    """
    reject_unknown_query(request, _NOTES_LIST_PARAMS, endpoint="GET /api/notes")
    conditions = []
    # 敏感隔离阶段 2：普通身份看不到敏感项目归属的纸条（未归属纸条仍可见）。
    if not is_privileged_request(request):
        conditions.append(visible_child_clause(Note))
    if active_only:
        conditions.append(Note.is_active == True)
    if unjudged:
        # 判据是「判断过没有」而不是「有没有项目」：判为独立想法的纸条不该再出现在未判列表里
        conditions.append(Note.judged_by.is_(None))
    if project:
        conditions.append(Note.project_id == project)
    if kind is not None:
        if kind not in NOTE_KINDS:
            raise HTTPException(
                status_code=422,
                detail=f"kind must be one of {list(NOTE_KINDS)}（不登记的值不筛，避免静默返全量）",
            )
        conditions.append(Note.kind == kind)
    if status is not None:
        if status not in NOTE_STATUSES:
            raise HTTPException(
                status_code=422,
                detail=f"status must be one of {list(NOTE_STATUSES)}（不登记的值不筛，避免静默返全量）",
            )
        conditions.append(Note.status == status)
    if status_in is not None:
        conditions.append(Note.status.in_(_parse_status_in(status_in)))
    if id_prefix and id_prefix.strip():
        # 2026-10-22：供 `tridea note status <8位前缀>` 解析用。
        # 空/纯空白 ⇒ 不筛（与 source_prefix 同口径，避免"给了参数反而返回全量"的意外）。
        conditions.append(Note.id.like(_escape_like(id_prefix.strip()) + "%", escape="\\"))

    total_q = select(func.count()).select_from(Note)
    for cond in conditions:
        total_q = total_q.where(cond)
    total = await db.scalar(total_q)

    # 单页上限夹取（与 app/api/insights.py 同法）：此前 size 不封顶，
    # 调用方可一次要求全表 —— 正是本任务修掉的缺口。
    eff_size = min(size, PAGE_SIZE_MAX)
    query = select(Note)
    for cond in conditions:
        query = query.where(cond)
    query = query.order_by(Note.created_at.desc()).offset((page - 1) * eff_size).limit(eff_size)
    items = (await db.execute(query)).scalars().all()

    return NoteList(items=items, total=total or 0)


@router.post("/judge", response_model=NoteJudgeResult, dependencies=[Depends(require_write_token)])
async def judge_notes(
    data: NoteJudgeBody,
    db: AsyncSession = Depends(get_db),
    request: Request = None,
):
    """批量写回纸条归属（判断由 agent 在既有轮次里完成，本端点只落库）。

    不新建判定服务、不调 LLM：agent 在自己的轮次里判断 project_id/priority 后调本端点。
    - 归属是元数据而非决策 ⇒ 不写谱系节点、不写 activity_log，留痕靠 judged_by/judged_at。
    - 已消费（consumed_at 非空）的纸条仍可写归属 —— 消费只封待办路径，不改元数据。
    - 逐条跳过而非整批失败：一条脏数据不该让整轮判定白跑。

    ⚠️ 敏感隔离阶段 3（写闸）：本端点两处都是"写隐藏资源"——
      ① 给一张**隐藏项目的纸条**写判定（目标行隐藏）；② 把纸条判到**隐藏项目**
      （`item.project_id` 指向隐藏项目，等于创建一条指向隐藏项目的归属）。
    两者都按**整请求 403** 处理（不是逐条 skip：逐条 skip 的 reason 会变成
    "这条存在但被拒"的可探测信号，而本仓写闸的统一语义是 403 + 定值 detail）。
    """
    # 空批 / 超批在入口拦；by 的白名单由 NoteJudgeBody 的字段校验负责（同样 422）
    if not data.items:
        raise HTTPException(status_code=422, detail="items must not be empty")
    if len(data.items) > PAGE_SIZE_MAX:
        raise HTTPException(
            status_code=422,
            detail=f"items must not exceed {PAGE_SIZE_MAX} per request",
        )
    # 先批量取被判定的纸条，hidden 判定一次查完（不在循环里 N+1）。
    target_ids = [item.note_id for item in data.items if item.note_id]
    notes_by_id = {}
    if target_ids:
        rows = (
            await db.execute(select(Note).where(Note.id.in_(target_ids)))
        ).scalars().all()
        notes_by_id = {n.id: n for n in rows}
    await require_write_visible(
        db, request,
        note_ids=list(notes_by_id),
        project_ids=[item.project_id for item in data.items if item.project_id],
    )

    updated: list[str] = []
    skipped: list[NoteJudgeSkipped] = []
    for item in data.items:
        # 跳过判据按固定次序短路：不存在 → 已软删 → 项目不存在 → 无结论可写 → 低置信 → 已判断
        note = await db.get(Note, item.note_id)
        if note is None:
            skipped.append(NoteJudgeSkipped(note_id=item.note_id, reason="not_found"))
            continue
        if not note.is_active:
            skipped.append(NoteJudgeSkipped(note_id=item.note_id, reason="inactive"))
            continue
        if item.project_id:
            project = await db.get(Project, item.project_id)
            if project is None:
                skipped.append(NoteJudgeSkipped(note_id=item.note_id, reason="project_not_found"))
                continue
        # 一条判断至少要落下一个结论：project_id 与 priority 全空 = 什么都没说，不落库
        # （判为「独立想法」= 只给 priority + judged_by，project_id 留空，属于有效结论）
        if item.project_id is None and item.priority is None:
            skipped.append(NoteJudgeSkipped(note_id=item.note_id, reason="nothing_to_write"))
            continue
        # 阈值只对"本次要写"生效：confidence 为空视为人工判断/无置信度，不被阈值拦
        if item.confidence is not None and item.confidence < JUDGE_MIN_CONFIDENCE:
            skipped.append(NoteJudgeSkipped(note_id=item.note_id, reason="low_confidence"))
            continue
        # 「已判断」判据同 unjudged 过滤：judged_by 有值就算判过（含判为独立想法），
        # 不覆盖既有结论 —— 改写要走 PATCH + force=true 且 judged_by=human
        if data.only_unassigned and note.judged_by:
            skipped.append(NoteJudgeSkipped(note_id=item.note_id, reason="already_assigned"))
            continue

        if item.project_id:
            note.project_id = item.project_id
        if item.priority is not None:
            note.priority = item.priority
        if item.confidence is not None:
            note.judge_confidence = item.confidence
        note.judged_by = data.by
        note.judged_at = datetime.utcnow()
        updated.append(item.note_id)

    await db.commit()
    return NoteJudgeResult(updated=updated, skipped=skipped, total=len(data.items))


@router.get("/summary")
async def notes_summary(
    request: Request,
    kind: str = "issue",
    project: str | None = None,
    db: AsyncSession = Depends(get_db),
):
    """按项目累计（issues 归 tridea 自管 · 2026-10-21）。

    **为什么必须单独一个端点**：`?kind=issue&status=open` 只能回答"有哪些 open issue"，
    回答不了「**哪个项目攒够 N 条了**」—— 而后者正是老板的原始诉求（req 149「问题可以累计记账」）。
    前端按页分组会随分页漂移（只统计本页 50 条），所以聚合必须在 SQL 里做。

    口径（与前端「未修/已修」一致）：
      · `open_n`  = status ∈ {open, working}（"处理中"也算未修，否则它会从待修视图消失）
      · `fixed_n` = status ∈ {fixed, wontfix}
      · `other_n` = 其余/空（存量脏数据如实带出，不隐藏）

    ⚠️ 路由顺序：本端点必须声明在 `GET /{note_id}` **之前**，否则会被后者按 note_id 吞掉。
    """
    # 未声明 query ⇒ 422（本仓铁律；`kindd=` 拼错不能静默按 kind='issue' 聚合一整库）
    reject_unknown_query(request, _NOTES_SUMMARY_PARAMS, endpoint="GET /api/notes/summary")
    if kind not in NOTE_KINDS:
        raise HTTPException(status_code=422, detail=f"kind 必须是 {'|'.join(NOTE_KINDS)}")
    conds = [Note.kind == kind, Note.is_active.is_(True)]
    # 敏感隔离阶段 2：按项目聚合的键就是 project_id —— 普通身份不能看到敏感项目的
    # 聚合行（否则「哪个项目攒够 N 条」连项目 id 都带出来）。与列表同一收窄条件。
    if not is_privileged_request(request):
        conds.append(visible_child_clause(Note))
    if project:
        conds.append(Note.project_id == project)
    unfixed = ("open", "working")
    fixed = ("fixed", "wontfix")
    rows = (
        await db.execute(
            select(Note.project_id, Note.status, func.count())
            .where(*conds)
            .group_by(Note.project_id, Note.status)
        )
    ).all()
    agg: dict[str | None, dict] = {}
    for pid, st, cnt in rows:
        e = agg.setdefault(
            pid, {"project_id": pid, "open": 0, "fixed": 0, "other": 0, "total": 0}
        )
        n = int(cnt or 0)
        e["total"] += n
        if st in unfixed:
            e["open"] += n
        elif st in fixed:
            e["fixed"] += n
        else:
            e["other"] += n
    items = sorted(agg.values(), key=lambda x: (-x["open"], -x["total"]))
    return {"kind": kind, "items": items, "total": sum(i["total"] for i in items)}


@router.get("/{note_id}", response_model=NoteResponse)
async def get_note(note_id: str, db: AsyncSession = Depends(get_db), request: Request = None):
    note = await db.get(Note, note_id)
    if not note:
        raise HTTPException(status_code=404, detail="Note not found")
    # 敏感隔离阶段 2：普通身份读敏感项目的纸条 ⇒ 404，与"纸条不存在"逐字相同。
    if await hidden_from_request(db, note.project_id, request):
        raise HTTPException(status_code=404, detail="Note not found")
    return note


@router.patch("/{note_id}", response_model=NoteResponse, dependencies=[Depends(require_write_token)])
async def update_note(
    note_id: str,
    data: NoteUpdate,
    db: AsyncSession = Depends(get_db),
    request: Request = None,
):
    note = await db.get(Note, note_id)
    if not note:
        raise HTTPException(status_code=404, detail="Note not found")
    # 敏感隔离阶段 3 写闸：隐藏项目的纸条 ⇒ 403（读侧 404）。
    if await hidden_from_request(db, note.project_id, request):
        raise HTTPException(status_code=403, detail=WRITE_FORBIDDEN_DETAIL)
    update_data = data.model_dump(exclude_unset=True)
    # 把可见纸条改绑到隐藏项目同样 403（归属变更与写目标两条判据同源）。
    if "project_id" in update_data:
        await require_write_visible(db, request, project_id=update_data["project_id"])
    content_changed = "content" in update_data and update_data["content"] != note.content
    model_fields = {"content", "author", "tags"}
    for key in model_fields:
        if key in update_data:
            setattr(note, key, update_data[key])

    # T-52 归属键与 model_fields 分开走（见 _apply_note_attribution）
    _apply_note_attribution(note, update_data, data.force)

    # ── 2026-10-21：issue 生命周期（老板拍板「issues 归 tridea 自管」）────────────
    # 跨字段判据放在**端点层**（这里读得到库里既有的 kind / project_id；schema 层看不到 DB）：
    #   · status 只在 kind='issue' 下有意义 —— 普通纸条没有生命周期
    #   · kind='issue' 必须归属项目 —— 否则「按项目回看累计」这条诉求永远不成立
    # 放在 attribution 之后：同一请求里既改 project_id 又改 kind 时，看到的是最终值。
    if "kind" in update_data or "status" in update_data:
        new_kind = update_data.get("kind") or note.kind or "note"
        new_status = update_data["status"] if "status" in update_data else note.status
        if new_kind not in NOTE_KINDS:
            raise HTTPException(
                status_code=422,
                detail=f"kind 必须是 {'|'.join(NOTE_KINDS)}，got {new_kind!r}",
            )
        if new_status is not None:
            if new_kind != "issue":
                raise HTTPException(
                    status_code=422,
                    detail="status 只对 kind='issue' 有意义（普通纸条没有生命周期）",
                )
            if new_status not in NOTE_STATUSES:
                raise HTTPException(
                    status_code=422,
                    detail=f"status 必须是 {'|'.join(NOTE_STATUSES)}，got {new_status!r}",
                )
        if new_kind == "issue" and not (update_data.get("project_id") or note.project_id):
            raise HTTPException(
                status_code=422,
                detail="kind='issue' 必须归属项目（否则无法按项目回看累计）",
            )
        note.kind = new_kind
        note.status = new_status

    if content_changed:
        note.embedding = None
        note.embedding_status = "pending" if data.embed_api_key else "missing"
        note.embedding_content_hash = content_hash(note.content)
        note.embedding_error = None
        await invalidate_combos_for_parent(db, note.id, "source_note_updated")

    if content_changed and data.embed_api_key:
        expected_hash = note.embedding_content_hash or content_hash(note.content)
        await create_job(
            db,
            job_type="note_embedding",
            payload=_embedding_job_payload(note.id, expected_hash, data, await _auto_fanout_enabled(db)),
            dedup_key=f"note:{note.id}:{expected_hash[:32]}",
            max_attempts=2,
        )
    else:
        await db.commit()
    await db.refresh(note)
    return note


@router.delete("/{note_id}", status_code=204, dependencies=[Depends(require_write_token)])
async def delete_note(
    note_id: str,
    request: Request,
    db: AsyncSession = Depends(get_db),
):
    """软删纸条（`is_active=False` + 级联作废 combo）。

    卡 67ba210c（老板 2026-10-04 裁决「只拦高风险写」）：**删数据属高风险** ⇒
    当有人当值时要求持租约；**无活跃租约时零行为变化**（不拦）。
    身份从 `by`（query）或 header `X-Actor` 取。
    """
    await require_lease_for(db, actor=_actor_from(request), action="delete_note")
    note = await db.get(Note, note_id)
    if not note:
        raise HTTPException(status_code=404, detail="Note not found")
    # 敏感隔离阶段 3 写闸：软删隐藏项目的纸条 ⇒ 403（读侧 404）。
    if await hidden_from_request(db, note.project_id, request):
        raise HTTPException(status_code=403, detail=WRITE_FORBIDDEN_DETAIL)
    note.is_active = False
    note.embedding_status = "inactive"
    note.embedding_error = None
    await invalidate_combos_for_parent(db, note.id, "source_note_deleted")
    # ★ **卡 81438d85（2026-10-08）：删纸条必须留痕**。
    #    修前本端点**零 `record_activity`**（实测 `grep -c record_activity note.py` = 0）⇒
    #    **删完什么都不记**。这比「actor 可伪造」更严重：
    #    伪造至少还留了个 `by` 值，而这里连「发生过这件事」都没有。
    #    ⚠️ **放在 `commit()` 之前**（`record_activity` 自己不 commit）⇒ 留痕与业务变更**原子一致**，
    #      不存在"纸条删了、账没记上"。
    await record_activity(
        db,
        actor=_actor_from(request) or "unattributed",
        action="delete_note",
        note="软删纸条",
        detail={"note_id": note.id, "is_active": False, "cascaded": "invalidate_combos_for_parent"},
    )
    await db.commit()


@router.post("/{note_id}/restore", response_model=NoteResponse, dependencies=[Depends(require_write_token)])
async def restore_note(
    note_id: str,
    request: Request,
    db: AsyncSession = Depends(get_db),
):
    """恢复一张被软删的纸条（`is_active=True`）。

    ## 卡 cf0dbd86（入口面 F-09）：**软删此前不可恢复**

    实测：全库 25 条软删里 **23 条从未被消费**；口径是它们**能读回**
    （`?active_only=false`）但**不能复活** —— 而默认读路径 `active_only=true` 让它们等于消失。
    **纸条是"进料口"**：误删/误判后无法恢复，只能重投 —— 而重投会丢原 id 与判定痕迹。

    ## 语义（与 `delete` 严格对称）

    · `delete` 做三件事：`is_active=False` + `embedding_status="inactive"` + **级联作废 combo**；
    · `restore` 做两件事：`is_active=True` + `embedding_status` 回到待重算；
      **但 `delete` 级联作废的 combo 不自动复活** —— 那是另一个决定（组合是"建议"，
      作废后重新生成要重新判据），**恢复纸条 ≠ 恢复它的组合建议**。这条不对称是刻意的。

    ## 身份与闸门

    与 `delete` 同一条纪律（老板 2026-10-04「只拦高风险写」）：**它也是高风险写**
    （把一条"已经消失"的数据放回用户可见面）⇒ 当有人当值时要求持租约；无活跃租约时零行为变化。
    """
    await require_lease_for(db, actor=_actor_from(request), action="restore_note")
    note = await db.get(Note, note_id)
    if not note:
        raise HTTPException(status_code=404, detail="Note not found")
    # 敏感隔离阶段 3 写闸：恢复隐藏项目的纸条 ⇒ 403（读侧 404）。
    if await hidden_from_request(db, note.project_id, request):
        raise HTTPException(status_code=403, detail=WRITE_FORBIDDEN_DETAIL)
    # ⚠️ **不许静默**（卡 cf0dbd86 验收标准第 2 条）：已经是活的再恢复 ⇒ 明确 409，
    #    而不是"悄悄成功"（那会让调用方以为它刚被恢复过）。
    if note.is_active:
        raise HTTPException(
            status_code=409,
            detail="这张纸条没有被删（is_active 已是 true）—— 恢复只对软删的纸条有意义。",
        )
    note.is_active = True
    # 回到"待重算"：向量可能因删除被标记 inactive，恢复后要重新算（由既有重算路径接管）。
    note.embedding_status = "pending"
    note.embedding_error = None
    # ★ 卡 81438d85：恢复纸条也必须留痕（修前同为零记录）。
    await record_activity(
        db,
        actor=_actor_from(request) or "unattributed",
        action="restore_note",
        note="恢复软删纸条",
        detail={"note_id": note.id, "is_active": True, "combos_revived": False},
    )
    await db.commit()
    await db.refresh(note)
    return note
