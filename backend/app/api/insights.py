"""自优化建议卡 API —— v4.0 P3（方案 §2.1 / §5.3.9 / §7.1）。

- GET  /api/insights          建议卡列表（writer/state/project 过滤，分页对齐 PAGE_SIZE_MAX）
- POST /api/insights          外部 agent 写入建议（writer+evidence+confidence+model 四缺一 422，
                              §5.3.9 约束 5，拒绝落库）；tridea 自身不生成建议
- POST /api/insights/{id}/adopt   采纳 → **只记决策，不建卡**（老板 2026-10-06：建议页停在
                              「建议阶段」，落卡 = 开始「计划」）+ record_lineage 写 adopt 节点；幂等
- POST /api/insights/{id}/to_task 把**已采纳**的建议显式转为任务卡（计划阶段的起点）。
                              未采纳 ⇒ 409；幂等（已有 source=insight:<id> 的卡就返回它）
- POST /api/insights/{id}/dismiss 忽略/稍后（state=snoozed|dismissed，默认 dismissed）
- POST /api/insights/{id}/revise  原地迭代同一条建议（T-53）：改前那版全文存档到
                              insight_revisions + revision += 1 + 写 revise 谱系节点；
                              每次必须带理由（note），状态不变（不自动复活打扰）
- GET  /api/insights/{id}/revisions 该建议的历史版本（revision 倒序，含当时的依据与理由）

路由注册：固定路径段（/adopt、/dismiss、/revise、/revisions）注册在含 {id} 的动态段之前
（P2 踩坑 2：路由遮蔽）。
"""

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

import logging
from datetime import datetime

from app.api.query_guard import reject_unknown_query
from app.api.tasks_ext import require_write_token
from app.constants import (
    BRANCH_LABEL_MAX,
    INSIGHT_STATES,
    LINEAGE_TITLE_MAX,
    PAGE_SIZE_MAX,
)
from app.database import get_db
# 敏感隔离阶段 2（总卡 267e64a4）：建议读路径过滤。
from app.sensitivity import (
    WRITE_FORBIDDEN_DETAIL,
    hidden_insight_ref,
    is_privileged_request,
    require_write_visible,
    visible_insight_clause,
    visible_note_ids,
)
from app.models.insight import Insight
from app.models.insight_revision import InsightRevision
from app.models.lineage import LineageNode
from app.models.note import Note
from app.models.project import Project
from app.models.task import Task
from app.schemas.insight import (
    InsightAdoptBody,
    InsightCreate,
    InsightDismissBody,
    InsightList,
    InsightResponse,
    InsightReviseBody,
    InsightReviseResult,
    InsightRevisionList,
    InsightRevisionResponse,
)
from app.schemas.task import TaskResponse
from app.services.activity import record_activity, sanitize_note
from app.services.lineage import record_lineage, unique_branch_label

router = APIRouter(prefix="/api/insights", tags=["insights"])

logger = logging.getLogger("tridea.insights")

# T-49：采纳理由并入任务 detail 的固定标记（便于解析与判重，不新增列）
ADOPT_GUIDANCE_MARK = "【采纳引导】"

# T-49b M8：决策理由的**唯一截断口径**。
# 同一条理由会落到两个库位：谱系 `lineage_nodes.note`（经 sanitize_note 截到
# ACTIVITY_NOTE_MAX_CHARS=2000，`services/activity.py`）与快照列
# `insights.decision_note`（VARCHAR(1000)，`models/insight.py`）。
# SQLite 不强制 VARCHAR 长度，但换严格库 >1000 会直接报错 / 与其他方言不一致，
# 且两处口径不同就会二次分叉。故**在入口就截到较小的那个上限**，谱系与快照
# 拿到的是同一个字符串（谱系 sanitize 的 2000 成为理论上限内的空操作）。
DECISION_NOTE_MAX_CHARS = 1000

# T-49b M6：终态互斥。adopted / dismissed 是决策终态，二者之间不得互改；
# snoozed 是中间态（可正常转终态），不在本表内。
_TERMINAL_STATE_LABEL = {"adopted": "采纳", "dismissed": "忽略"}


def _fit_decision_note(note: str) -> str:
    """决策理由 → 谱系 note 与快照共用的同一份文本（先脱敏再截断）。"""
    return sanitize_note(note)[:DECISION_NOTE_MAX_CHARS]


# ── D2 分支契约：dismiss 是**分支根产出方**之一（docs/plans/lineage-branch-contract.md §2 #3）──
# 实测今日 9 个分支根里 6 个来自本端点（actor human 3 + agent:hermes-cron 3，§0.2 N5）。
# 契约为这两条写入路径补 branch_label + title：没有显示名时，前端 9 条泳道会因 label
# 全空而全部落到同一个兜底分组里（§0.3 C3：9 条分支被压成 1 条）。
DISMISS_BRANCH_LABEL_PREFIX = "建议#"


async def _fill_branch_root_meta(db: AsyncSession, node: LineageNode, insight: Insight) -> None:
    """补齐分支根的 `branch_label` + `title`（幂等：已填不覆盖）。

    - `branch_label` = `建议#<insight.id 前 8 位>`：定长 11 字符，**天然唯一**（重名会让前端
      把两条分支压进同一条泳道，见 `services/lineage.py` 的 `unique_branch_label` 注释），
      且不像 insight.title 那样可能与别的建议撞前缀。仍走 `unique_branch_label` 兜底，
      同 root 内被占用则追加序号（保证"泳道名唯一"这条不变量在异常数据下也成立）。
    - `title` = `insight.title` 截到列宽 `LINEAGE_TITLE_MAX`。
    - 两者与 `lineage_nodes.branch_label` 的 VARCHAR(20) 一样**必须显式截断**：SQLite
      不强制列宽（实测写入 30 字符原样存回，不报错也不截断，见 constants.BRANCH_LABEL_MAX）。
    """
    if not node.branch_label:
        base = f"{DISMISS_BRANCH_LABEL_PREFIX}{insight.id[:8]}"[:BRANCH_LABEL_MAX]
        node.branch_label = await unique_branch_label(
            db, root_id=node.root_id or node.id, base=base
        )
    if not node.title:
        node.title = (insight.title or "")[:LINEAGE_TITLE_MAX]


def _reject_terminal_conflict(insight: Insight, target: str) -> None:
    """终态互斥（M6）：已 adopted 不可再 dismiss，已 dismissed 不可再 adopt。"""
    cur = insight.state
    if target in _TERMINAL_STATE_LABEL and cur in _TERMINAL_STATE_LABEL and cur != target:
        raise HTTPException(
            status_code=409,
            detail=f"该建议已{_TERMINAL_STATE_LABEL[cur]}，不可再改",
        )


async def _reject_consumed_note_refs(db: AsyncSession, evidence: list | None) -> None:
    """T-44 消费闭环硬闸（create 与 revise 共用）：拒绝引用已消费（已沉淀）的纸条。

    CLI/外部 agent 直调 API 绕过前端，所以必须后端 422。
    """
    for ref in evidence or []:
        if not isinstance(ref, str):
            continue
        ref_id = ref[len("note:"):] if ref.startswith("note:") else ref
        ref_note = await db.get(Note, ref_id)
        if ref_note is not None and ref_note.consumed_at is not None:
            raise HTTPException(
                status_code=422,
                detail=f"note already consumed (by {ref_note.consumed_reason or 'unknown'})",
            )


def _write_decision_snapshot(insight: Insight, note: str, actor: str) -> None:
    """同事务写只读快照（T-49b M9：谱系 note 才是事实源，此三列是镜像）。"""
    insight.decision_note = note
    insight.decided_by = actor
    insight.decided_at = datetime.utcnow()


def _append_adopt_guidance(detail: str, note: str) -> str:
    """把采纳理由追加到任务 detail（不覆盖原文；已有引导则不再重复追加）。"""
    if not note:
        return detail
    if ADOPT_GUIDANCE_MARK in (detail or ""):
        return detail
    base = (detail or "").rstrip()
    return f"{base}\n\n{ADOPT_GUIDANCE_MARK}{note}" if base else f"{ADOPT_GUIDANCE_MARK}{note}"



#: 本端点接受的 query 参数名（守卫见 query_guard；卡 d50be7be）。
_INSIGHTS_LIST_PARAMS = frozenset({"writer", "state", "project", "page", "size"})


@router.get("")
async def list_insights(
    request: Request,
    writer: str | None = Query(default=None),
    state: str | None = Query(default=None),
    project: str | None = Query(default=None),
    page: int = Query(default=1, ge=1),
    size: int = Query(default=50, ge=1),
    db: AsyncSession = Depends(get_db),
):
    reject_unknown_query(request, _INSIGHTS_LIST_PARAMS, endpoint="GET /api/insights")
    conditions = []
    # 敏感隔离阶段 2：目标项目 + related_project_ids（JSON 数组）双条件；
    # 无条件加在 total 之前 ⇒ total 与 items 同口径（否则总数差可反推敏感建议条数）。
    if not is_privileged_request(request):
        conditions.append(visible_insight_clause())
    if writer:
        conditions.append(Insight.writer == writer)
    if state:
        if state not in INSIGHT_STATES:
            raise HTTPException(status_code=422, detail=f"state must be one of {INSIGHT_STATES}")
        conditions.append(Insight.state == state)
    if project:
        conditions.append(Insight.target_project_id == project)

    # T-33：锁 = 唯一总闸。加锁项目「不接受建议」——
    # 其建议一律不出现在列表中（不删除，解锁即恢复）。
    # 必须加在 total 计算之前，否则分页总数与实际条目不一致（会出空页）。
    # 用「排除加锁项目」而非「只包含某状态」，保证无 target_project_id 的
    # 全局建议（target_project_id 为空）不受影响。
    locked_ids = (
        await db.scalars(select(Project.id).where(Project.is_locked.is_(True)))
    ).all()
    if locked_ids:
        locked_set = set(locked_ids)
        conditions.append(
            (Insight.target_project_id.is_(None))
            | (~Insight.target_project_id.in_(locked_set))
        )

    total_q = select(func.count()).select_from(Insight)
    for cond in conditions:
        total_q = total_q.where(cond)
    total = await db.scalar(total_q)

    eff_size = min(size, PAGE_SIZE_MAX)
    query = select(Insight)
    for cond in conditions:
        query = query.where(cond)
    query = query.order_by(Insight.created_at.desc()).offset((page - 1) * eff_size).limit(eff_size)
    items = (await db.execute(query)).scalars().all()
    # ★ **卡 3d3464b9 的 CR（自审角度 lease，2026-10-07）：把「当前基线」注入读路径**。
    #
    # **缺陷（实测，生产）**：同一张上游卡上**两处口径分叉** ——
    #   · `latest_compare_url` 用的是**活基线**（`.../compare/dsh-v0.2.0-rc.2...`，来自 project 档案）；
    #   · 而 `evidence.known_version` 是**落卡那刻的冻结快照**（`dsh-v0.1.7-alpha.2`）。
    #   ⇒ 老板看到「本机 0.2.0-rc.2 vs 基线 0.1.7-alpha.2」并排而困惑（卡 3d3464b9 的原始现象）。
    #   ⇒ 根因：`known_version` 全仓**只有一处写入**（落卡那刻），刷新函数**明确排除**它
    #     （纪律：「绝不动的：known_version（人的决定）」）⇒ 卡片**永久冻结**在旧基线。
    #
    # **修法选「读取时注入活值」而不是「刷新时同步」**：
    #   ① 那条纪律的**本意**是「自动化不该替人做判断」—— 而**读取时用当前档案值**不是替人做判断，
    #      是**如实反映档案**（档案本身就是人写的）；
    #   ② `compare_url` **已经在用活值** ⇒ 本修法是**与既有行为一致**，
    #      而"刷新时同步"反而会引入第三套口径；
    #   ③ 落卡快照**不丢** —— 它仍在库里（作为历史），只是**判据读活值**。
    #
    # ⚠️ **只注入 `known_version`**，不动 evidence 的其他键（那些是"世界现在的样子"，由刷新维护）。
    await _inject_live_baseline(db, items)
    return InsightList(items=[InsightResponse.model_validate(i) for i in items], total=total or 0)


async def _inject_live_baseline(db: AsyncSession, items: list) -> None:
    """把**当前**的项目基线注入上游卡的 `evidence.known_version`（只读注入，**不落库**）。

    卡 3d3464b9 / 自审角度 lease 的 CR（2026-10-07）。见调用点上方那段注释的完整论证。

    ## 为什么必须"读时注入"而不是"写时同步"

    `known_version` 的语义是「**我们决定站在哪一版**」—— **人的决定**。
    代码里有一条明写纪律「绝不动的：`known_version`（人的决定）」，
    所以刷新函数**刻意不碰它**。那条纪律是对的，但它导致了一个副作用：
    **人改了基线，卡片不跟随** —— 卡片永久停在落卡那天的基线。

    而 `latest_compare_url` **已经在用活值**（它每次刷新都按当前档案重算）⇒
    **同一张卡两处口径分叉**。

    ⇒ 本函数在**读路径**上把 `known_version` 换成**当前档案值**：
      · 纪律不被破坏（不写库、不改人的决定）；
      · 与 `compare_url` 的口径**统一**（都反映"现在"）；
      · 落卡快照**仍在库里**（作为历史），只是判据读活值。

    ⚠️ **只注入 `known_version`**：evidence 的其他键是"世界现在的样子"，由刷新函数维护，不在这里碰。
    """
    proj_ids = {
        i.target_project_id for i in items
        if getattr(i, "target_project_id", None) and isinstance(i.evidence, list)
    }
    if not proj_ids:
        return
    rows = (await db.execute(
        select(Project.id, Project.upstream_known_version).where(Project.id.in_(proj_ids))
    )).all()
    live = {pid: (kv or "").strip() for pid, kv in rows}
    # ⚠️ 用**浅拷贝**注入（不就地改 ORM 对象）—— 本函数只读，不得因"注入显示值"而让 session 标脏落库。
    for ins in items:
        pid = getattr(ins, "target_project_id", None)
        kv = live.get(pid)
        if not kv or not isinstance(ins.evidence, list):
            continue
        new_ev = []
        for ev in ins.evidence:
            if isinstance(ev, dict) and ev.get("type") == "upstream":
                ev = {**ev, "known_version": kv}
                # ★ **必须同时把 `latest_compare_url` 的基线段也换成活值**
                #   （自审角度 3b 复核的 CR-b，2026-10-08）——
                #   **我第一版只换了 known_version，结果制造了 8 处新分叉**：
                #     known = 活值（`dsh-v0.2.0-rc.2`）而 compare base = 旧值（`dsh-v0.1.7-alpha.2`）。
                #   ⇒ 那**正是本卡要消灭的形态**（同一 evidence 内两处口径不一致），只是换了个方向。
                #   （复核者实测：compare_base 与当前值一致 **11/20**，修前是 19/20 —— 我把它改坏了。）
                #
                # **为什么 compare_url 该跟着变**：它是**计算值**（"从基线比到最新"），不是人的决定 ——
                #   基线变了它本来就该变。而 `known_version` 是人的决定的**快照**，
                #   两者在"反映当前"这一点上必须同源。
                cu = ev.get("latest_compare_url")
                if isinstance(cu, str) and "/compare/" in cu and "..." in cu:
                    head, _, tail = cu.partition("/compare/")
                    base_old, _, head_v = tail.partition("...")
                    if base_old and head_v and base_old != kv:
                        ev["latest_compare_url"] = f"{head}/compare/{kv}...{head_v}"
            new_ev.append(ev)
        ins.evidence = new_ev


@router.post("", response_model=InsightResponse, status_code=201,
             dependencies=[Depends(require_write_token)])
async def create_insight(
    data: InsightCreate,
    db: AsyncSession = Depends(get_db),
    request: Request = None,
):
    # §5.3.9 约束 5：writer+evidence+confidence+model 四缺一由 pydantic 在入口 422 拒绝。
    # evidence 强制非空引用校验：至少需要一个依据 id（空列表视为无依据，拒绝落库）
    if not data.evidence:
        raise HTTPException(status_code=422, detail="evidence is required (at least one reference id)")
    # 敏感隔离阶段 3 写闸（必须早于 consumed 检查 —— 那一步会把"纸条已消费"回显出去）：
    #   ① target/related 指向隐藏项目 ⇒ 403（否则会造出挂到隐藏项目上的建议）；
    #   ② evidence 引用隐藏项目的纸条 ⇒ 403（建议后续 dismiss 会触发纸条消费结算，
    #     那是对隐藏 note 行的真实写入）。
    await require_write_visible(
        db, request,
        project_id=data.target_project_id,
        project_ids=list(data.related_project_ids or []),
        note_ids=[
            ref[len("note:"):] if isinstance(ref, str) and ref.startswith("note:") else ref
            for ref in (data.evidence or [])
            if isinstance(ref, str)
        ],
    )
    # T-44 消费闭环硬闸：拒绝引用已消费（已沉淀）的纸条生成新建议。
    # CLI/外部 agent 直调 API 绕过前端，所以必须后端 422。
    await _reject_consumed_note_refs(db, data.evidence)
    if not data.writer or not data.writer.strip():
        raise HTTPException(status_code=422, detail="writer is required (human | agent:<name>)")
    if not data.model or not data.model.strip():
        raise HTTPException(status_code=422, detail="model is required for traceability")

    # T-33：锁 = 唯一总闸。加锁项目「不接受建议」——拒绝为其新建建议。
    # 409（而非 422）：请求本身格式合法，只是目标当前处于拒绝接受建议的状态。
    if data.target_project_id:
        target = await db.get(Project, data.target_project_id)
        if target is not None and target.is_locked:
            raise HTTPException(
                status_code=409,
                detail=f"项目「{target.name}」已加锁，不接受任何建议；如需恢复请先解锁",
            )

    insight = Insight(
        kind=data.kind,
        target_project_id=data.target_project_id,
        related_project_ids=data.related_project_ids or [],
        title=data.title,
        rationale=data.rationale,
        evidence=data.evidence,
        risk=data.risk,
        risk_level=data.risk_level,
        effort=data.effort,
        state=data.state,
        writer=data.writer,
        model=data.model,
        confidence=data.confidence,
    )
    db.add(insight)
    await db.commit()
    await db.refresh(insight)
    # ★ **CR-a（自审角度 3b 复核，2026-10-08）：本端点的响应也必须注入活基线**。
    #    修前只有 `GET /api/insights`（列表）注入了 ⇒ **同一张卡"列表里是活值、操作后响应是冻结值"**，
    #    而前端把该响应当场写回 state（`InsightsPage.tsx` 的 adopt/dismiss 分支）⇒ **用户可见的基线跳变**：
    #    把卡"稍后/忽略/采纳"，基线回退到旧值；刷新页面又变回活值。
    await _inject_live_baseline(db, [insight])
    return insight


@router.post("/{insight_id}/adopt", response_model=InsightResponse,
             dependencies=[Depends(require_write_token)])
async def adopt_insight(
    insight_id: str,
    body: InsightAdoptBody | None = None,
    db: AsyncSession = Depends(get_db),
    request: Request = None,
):
    insight = await db.get(Insight, insight_id)
    if not insight:
        raise HTTPException(status_code=404, detail="Insight not found")
    # 敏感隔离阶段 3 写闸：隐藏建议 ⇒ 403（本端点会写谱系 adopt 节点，属对隐藏资源的写）。
    if await hidden_insight_ref(db, insight, request):
        raise HTTPException(status_code=403, detail=WRITE_FORBIDDEN_DETAIL)

    # T-49b M6：终态互斥 —— 已 dismissed 的建议不可再 adopt
    _reject_terminal_conflict(insight, "adopted")

    # T-49 §0.3：actor 由调用方传入（默认 human）；理由可空白、无长度/分类限制
    actor = body.by if body else "human"
    # T-49b M8：谱系 note 与快照取同一份（已截断）文本，避免两处口径不一
    note = _fit_decision_note((body.note or "").strip() if body else "")

    # 幂等：state 已为 adopted 时再次 adopt **不重复写谱系节点**（返回现有结果）。
    #
    # ⚠️ **判据在 2026-10-06 改过一次，这里留档**：
    #    修前这里先查"有没有 `source=insight:<id>` 的 Task"，**有才**走幂等分支。
    #    而采纳现在**不建卡** ⇒ 那个 Task 永远不存在 ⇒ 幂等分支**永不进入** ⇒
    #    **每调一次 adopt 就多写一个谱系 adopt 节点**（实测：调两次得到 2 个节点）。
    #    抓到它的是 `test_t49_decision_reason.py` 的 `assert len(ad) == 1`。
    #    ⇒ 幂等判据改为**查谱系节点本身**（它才是"采纳"这个判断的留痕，与有无卡无关）。
    if insight.state == "adopted":
        existing = await db.scalar(
            select(Task).where(Task.source == f"insight:{insight.id}")
        )
        adopt_node_existing = await db.scalar(
            select(LineageNode).where(
                LineageNode.source_ref == insight.id,
                LineageNode.node_type == "adopt",
            )
        )
        # 已采纳：卡可能没有（新语义），但**谱系节点一定有**（那是采纳的留痕）。
        if adopt_node_existing is not None:
            # 仅当本次带了理由而快照仍为空时补写一次（快照 + 卡 detail 引导，若有卡）
            if note and not (insight.decision_note or ""):
                if existing is not None:
                    existing.detail = _append_adopt_guidance(existing.detail or "", note)
                _write_decision_snapshot(insight, note, actor)
                # T-49b M9：快照只是谱系镜像，补写镜像必须同步补写事实源，
                # 否则「冲突时以谱系为准」会退化成「以过期值为准」。
                adopt_node_existing.note = note
                await db.commit()
                if existing is not None:
                    await db.refresh(existing)
            # ⚠️ **必须返回 Insight**（本端点的 `response_model=InsightResponse`）。
            #    我第一版写 `return existing if existing is not None else insight` ——
            #    当卡存在时返回的是 **Task** ⇒ FastAPI 校验失败 ⇒ **500**。
            #    抓到它的是**生产端到端实测**（对一条已采纳且已转任务的建议再 adopt）。
            #    既有测试没覆盖"已采纳 + 已有卡"这条路径（那是新语义下的常见态）。
            # ★ **CR-a（自审角度 3b 复核，2026-10-08）：本端点的响应也必须注入活基线**。
            #    修前只有 `GET /api/insights`（列表）注入了 ⇒ **同一张卡"列表里是活值、操作后响应是冻结值"**，
            #    而前端把该响应当场写回 state（`InsightsPage.tsx` 的 adopt/dismiss 分支）⇒ **用户可见的基线跳变**：
            #    把卡"稍后/忽略/采纳"，基线回退到旧值；刷新页面又变回活值。
            await _inject_live_baseline(db, [insight])
            return insight

    # ⚠️ **老板 2026-10-06 定调（逐字）**：
    #    「建议页面他就应该停留在**建议阶段**，落卡的话，那就是开始**计划**了。」
    #    「**建议页面 不应该直接生成任务卡片的，只有通过授权的才能写成任务卡片。**
    #      不然任务卡片上面会挂很多没有授权的任务，导致混淆。」
    #
    # ⇒ **采纳 = 建议阶段的终点（判断：这条值得做）**，产物是**决策记录 + 谱系节点**；
    #   **建卡 = 计划阶段的起点（决定：现在开始做它）**，是**另一个独立动作**。
    #
    # 修前这里**直接建 `Task(status="inbox")`** ⇒ 点一下「采纳」就把"开始计划"这个决定替人做了。
    # 实测证据：前端按钮逐字写着「采纳 → 生成任务」；且 62 张升级信号**只被采纳过 2 次**
    # （那 2 张还不是升级类）—— 因为没人会去"采纳"一条"要不要升级"，那不是待办。
    #
    # ⇒ 现在只记决策，**不建卡**；要建卡走 `POST /{id}/to_task`（显式、独立、幂等）。
    #
    # ⚠️ **但我第一版改写时把下面这段 `record_lineage` 一起删掉了** —— 被既有测试
    #    `test_lineage_branches.py::test_node_type_status_mapping_six_values` 抓到
    #    （它断言采纳后 `GET /api/lineage?source_ref=<insight>` 有恰好 1 个 adopt 节点）。
    #    **「不建卡」不等于「不记决策」** —— 谱系节点正是"采纳"这个判断的留痕，必须留。
    #    （这正是"删+插的原子替换要两头查"那条纪律的现场：我删掉了要删的，也删掉了不该删的。）
    # project 继承 target_project_id（谱系节点要绑项目）
    project_id = insight.target_project_id
    # record_lineage 写 adopt 节点：note=人的理由（空则回退 rationale/title，不退化）；
    # actor=调用方（老板拍板「谁用就谁记」）
    await record_lineage(
        db,
        node_type="adopt",
        source_ref=insight.id,
        project_id=project_id,
        note=note or (insight.rationale or insight.title),
        actor=actor,
    )
    insight.state = "adopted"
    # T-49：同事务写只读快照（谱系仍是决策账单一事实源）
    _write_decision_snapshot(insight, note, actor)
    await db.commit()
    await db.refresh(insight)
    # ★ **CR-a（自审角度 3b 复核，2026-10-08）：本端点的响应也必须注入活基线**。
    #    修前只有 `GET /api/insights`（列表）注入了 ⇒ **同一张卡"列表里是活值、操作后响应是冻结值"**，
    #    而前端把该响应当场写回 state（`InsightsPage.tsx` 的 adopt/dismiss 分支）⇒ **用户可见的基线跳变**：
    #    把卡"稍后/忽略/采纳"，基线回退到旧值；刷新页面又变回活值。
    await _inject_live_baseline(db, [insight])
    return insight


@router.post("/{insight_id}/to_task", response_model=TaskResponse,
             dependencies=[Depends(require_write_token)])
async def insight_to_task(
    insight_id: str,
    body: InsightAdoptBody | None = None,
    db: AsyncSession = Depends(get_db),
    request: Request = None,
):
    """把**已采纳**的建议显式转为任务卡（老板 2026-10-06 定调）。

    ## 为什么它与 adopt 分开

    老板逐字：「建议页面他就应该停留在**建议阶段**，落卡的话，那就是开始**计划**了。」
    ⇒ **采纳 = 判断"这条值得做"**（建议阶段终点）；**转任务 = 决定"现在开始做它"**（计划阶段起点）。
    修前两者被压在同一个按钮里 ⇒ 点一下「采纳」就替人做了"开始计划"的决定。

    ## 为什么仍然要有这个端点（而不是让人手动 `task add`）

    老板：「我可以直接和 ai 对话，ai 建卡。**只是不会自动建卡而已**。」
    ⇒ AI 手建卡的通道是 `POST /api/tasks`（`source` 可传）。但**手动建卡会丢掉与建议的关联**：
    `source=insight:<id>` 是"这张卡从哪条建议来"的**唯一凭据**（幂等去重也靠它）。
    ⇒ 本端点 = **AI 建卡时用的那个显式入口**：它带来源、幂等、且强制"先采纳"。

    ## 前置条件（**不可跳过**）

    `state` 必须是 `adopted` —— 即**必须先做"判断"**。未采纳就转任务 ⇒ **409**。
    这条是老板那句话的直接落地：「不能跳过建议阶段直接进计划」。

    ## 幂等

    已有 `source=insight:<id>` 的卡 ⇒ 直接返回它，**不建第二张**（与 adopt 的幂等口径一致）。
    """
    insight = await db.get(Insight, insight_id)
    if not insight:
        raise HTTPException(status_code=404, detail="Insight not found")
    # 敏感隔离阶段 3 写闸：隐藏建议 ⇒ 403（会把隐藏内容复制进新任务卡）。
    if await hidden_insight_ref(db, insight, request):
        raise HTTPException(status_code=403, detail=WRITE_FORBIDDEN_DETAIL)

    # ★ 前置：必须先采纳（跳过"判断"直接"计划" ⇒ 拒）
    if insight.state != "adopted":
        raise HTTPException(
            status_code=409,
            detail=(
                f"建议当前状态是 {insight.state!r}，不能直接转为任务 —— "
                "建议页停在「建议阶段」，**先采纳**（判断值得做）才谈得上「开始计划」。"
            ),
        )

    # 幂等：已有卡就返回它（不建第二张）
    existing = await db.scalar(select(Task).where(Task.source == f"insight:{insight.id}"))
    if existing is not None:
        return existing

    actor = body.by if body else "human"
    note = _fit_decision_note((body.note or "").strip() if body else "")

    # project 继承 target_project_id（须真实存在；否则 400，避免孤儿 FK）
    project_id = insight.target_project_id
    if project_id and not await db.get(Project, project_id):
        raise HTTPException(status_code=400, detail="target project not found")

    task = Task(
        title=insight.title,
        detail=_append_adopt_guidance(insight.rationale or "", note or (insight.decision_note or "")),
        project_id=project_id,
        status="inbox",
        source=f"insight:{insight.id}",
        evidence=insight.evidence,
        risk=insight.risk,
        risk_level=insight.risk_level,
    )
    db.add(task)
    await db.flush()

    await record_activity(
        db,
        task_id=task.id,
        actor=actor,
        action="create",
        to_status=task.status,
        note=f"insight → task: {insight.title}",
        detail={"endpoint": "POST /api/insights/{id}/to_task", "insight_id": insight.id},
    )
    # 谱系：记一条 plan 节点（与 adopt 分开 —— 它们是两个不同的决定）
    await record_lineage(
        db,
        # node_type 必须落在 `LINEAGE_NODE_TYPES` 白名单内（promote/complete/adopt/reject/fork/revise）。
        # 「建议被提升为任务」语义上就是 **promote**（不是 adopt —— 那是"采纳"这个判断）。
        node_type="promote",
        source_ref=insight.id,
        project_id=project_id,
        note=note or f"由建议转为任务卡 {task.id[:8]}",
        actor=actor,
    )
    await db.commit()
    await db.refresh(task)
    return task


@router.post("/{insight_id}/dismiss", response_model=InsightResponse,
             dependencies=[Depends(require_write_token)])
async def dismiss_insight(
    insight_id: str,
    body: InsightDismissBody | None = None,
    db: AsyncSession = Depends(get_db),
    request: Request = None,
):
    insight = await db.get(Insight, insight_id)
    if not insight:
        raise HTTPException(status_code=404, detail="Insight not found")
    # 敏感隔离阶段 3 写闸：隐藏建议 ⇒ 403（会写谱系 reject 节点 + 触发纸条结算）。
    if await hidden_insight_ref(db, insight, request):
        raise HTTPException(status_code=403, detail=WRITE_FORBIDDEN_DETAIL)
    state = body.state if body else "dismissed"
    if state not in ("snoozed", "dismissed"):
        raise HTTPException(status_code=422, detail="dismiss state must be one of snoozed|dismissed")
    # T-49b M6：终态互斥 —— 已 adopted 的建议不可再 dismiss
    _reject_terminal_conflict(insight, state)

    note = _fit_decision_note((body.note or "").strip() if body else "")
    actor = body.by if body else "human"
    insight.state = state
    # T-49：终态「忽略」写谱系 reject 节点（决策账单一事实源）。
    # 理由可空白 —— note 为空时用兜底文案（谱系 note 必填），含建议标题便于日后检索。
    # snoozed（稍后）非终态 → 不写节点、不写决策快照。
    if state == "dismissed":
        # T-49b M5 幂等：同一条 insight 重复 dismiss 不得无限写 reject 节点
        # （CLI/API 重试很常见，多写会让「N 次理由」污染谱系账本）。
        reject_node = await db.scalar(
            select(LineageNode)
            .where(
                LineageNode.source_ref == insight.id,
                LineageNode.node_type == "reject",
            )
            .order_by(LineageNode.created_at)
        )
        if reject_node is None:
            reject_node = await record_lineage(
                db,
                node_type="reject",
                source_ref=insight.id,
                project_id=insight.target_project_id,
                note=note or f"用户未填写理由（忽略建议：{insight.title}）",
                actor=actor,
            )
            _write_decision_snapshot(insight, note, actor)
            # T-44 消费闭环：仅 dismissed（终态）触发纸条结算；snoozed（稍后）不算消费。
            # insight.evidence 存裸引用 id（实测形态），note id 无前缀；settle 内部两种形态都认。
            # ── 敏感隔离（task-18 / 复核 R2）：**存量间接写**也要过滤 ──────────────
            # create/revise 已按 note_ids 拦（新数据写不进隐藏引用），但**存量**可见建议的
            # evidence 可能含隐藏纸条裸 id ⇒ 普通身份 dismiss 一张可见建议，会经由可见行
            # 改写隐藏纸条的 consumed_at/consumed_reason。剔除隐藏 id 后再结算；
            # 不 403（dismiss 本身是合法事件），特权身份不筛。
            if isinstance(insight.evidence, list):
                note_ids = [e for e in insight.evidence if isinstance(e, str) and e]
                note_ids, hidden_settle_skipped = await visible_note_ids(
                    db, note_ids, privileged=is_privileged_request(request)
                )
                if hidden_settle_skipped:
                    logger.info(
                        "SENSITIVE_SKIP path=insight_dismiss_settlement reason=hidden_note "
                        "count=%d insight_id=%s", hidden_settle_skipped, insight.id,
                    )
                if note_ids:
                    from app.services.note_lifecycle import settle_note_consumption
                    await settle_note_consumption(
                        db, note_ids, reason=f"insight:{insight.id} dismissed"
                    )
        elif note and not (insight.decision_note or ""):
            # 重复忽略：不新增节点，仅补写理由（快照 + 谱系 note 同步，见 T-49b M9）
            reject_node.note = note
            _write_decision_snapshot(insight, note, actor)
        # D2 §2 幂等义务（分支契约）：**两条分支都要**补齐分支根的显示名与标题 ——
        # 上次 dismiss 写的节点若发生在契约上线前，它带着空 label/title；只补"新节点"
        # 等于"先重复 dismiss 的存量永远填不上"。已填过的不覆盖（人的数据优先）。
        await _fill_branch_root_meta(db, reject_node, insight)
    await db.commit()
    await db.refresh(insight)
    # ★ **CR-a（自审角度 3b 复核，2026-10-08）：本端点的响应也必须注入活基线**。
    #    修前只有 `GET /api/insights`（列表）注入了 ⇒ **同一张卡"列表里是活值、操作后响应是冻结值"**，
    #    而前端把该响应当场写回 state（`InsightsPage.tsx` 的 adopt/dismiss 分支）⇒ **用户可见的基线跳变**：
    #    把卡"稍后/忽略/采纳"，基线回退到旧值；刷新页面又变回活值。
    await _inject_live_baseline(db, [insight])
    return insight


# ── T-53：原地迭代（revise）+ 版本历史（revisions）──────────────────────
# 老板口径：纸条 → 建议 → 等审批；**没审批时如果有新方向，要能原地迭代同一条建议**，
# 而不是新建一条（新建必然碎成一堆重复建议）。体系 = 进化（revision 递增 +
# 改前那版全文留档）+ 谱系追踪（每次进 lineage_nodes 写 revise 节点）。


def _revision_no_op(insight: Insight, body: InsightReviseBody) -> bool:
    """幂等判据：请求里的**内容**与当前状态逐一相同 → 本次不产生任何变化。

    - 只对比显式字段（None = 未提及，不参与判定）；
    - **修订理由不参与本判定**（方案口径：内容未变则不新增版本）。只换理由不算一次
      迭代，否则理由本身会成为版本噪声源，谱系被无变化的节点淹没；
    - 推论：只给理由、什么内容字段都不给 = 内容没变 = 不是一次修订（changed=false）；
    - 例外：`resurface` 是一次**状态变更**（人要求把 snoozed 拉回待裁队列），
      不能因为"内容没变"被当成 no-op 挡掉。
    """
    if body.title is not None and body.title.strip() != (insight.title or ""):
        return False
    if body.rationale is not None and body.rationale != (insight.rationale or ""):
        return False
    if body.risk is not None and body.risk != (insight.risk or ""):
        return False
    if body.evidence is not None and list(body.evidence) != list(insight.evidence or []):
        return False
    if body.confidence is not None and body.confidence != insight.confidence:
        return False
    if body.model is not None and body.model.strip() != (insight.model or ""):
        return False
    if body.resurface and insight.state == "snoozed":
        return False
    return True


@router.post("/{insight_id}/revise", response_model=InsightReviseResult,
             dependencies=[Depends(require_write_token)])
async def revise_insight(
    insight_id: str,
    body: InsightReviseBody,
    db: AsyncSession = Depends(get_db),
    request: Request = None,
):
    """原地迭代同一条建议（T-53）：不新建、改前那版留档、每次带理由进谱系。"""
    insight = await db.get(Insight, insight_id)
    if not insight:
        raise HTTPException(status_code=404, detail="Insight not found")
    # 敏感隔离阶段 3 写闸：隐藏建议 ⇒ 403（会写版本快照 + 谱系 revise 节点）。
    if await hidden_insight_ref(db, insight, request):
        raise HTTPException(status_code=403, detail=WRITE_FORBIDDEN_DETAIL)

    # 终态（adopted / dismissed）= 决策已闭合，不得再原地迭代（M6 终态互斥同一精神）
    if insight.state in _TERMINAL_STATE_LABEL:
        raise HTTPException(
            status_code=409,
            detail=f"该建议已{_TERMINAL_STATE_LABEL[insight.state]}，不可再修订",
        )

    # 修订理由必填（与 services/lineage.py 的账本纪律同一判据）：空白 = 改方向不留理由
    note = (body.note or "").strip()
    if not note:
        raise HTTPException(status_code=422, detail="note is required for revision")

    # 误报比漏报严重：只有人显式 resurface 才允许 snoozed → new；agent 不得自动复活打扰
    if body.resurface and body.by != "human":
        raise HTTPException(status_code=422, detail="resurface requires by=human")

    # 依据给空列表 = 无依据的建议，违 §5.3.9；要「不改依据」就别传该字段 → 422
    if body.evidence is not None and not body.evidence:
        raise HTTPException(status_code=422, detail="evidence must not be empty")
    # 显式清空 model = 抹掉事后归因能力（§5.3.9 可追溯性）；要「不改」就别传该字段
    if body.model is not None and not body.model.strip():
        raise HTTPException(status_code=422, detail="model must not be empty")

    # 敏感隔离阶段 3：新依据引用隐藏纸条 ⇒ 403（同 create；且必须早于 consumed 检查）
    await require_write_visible(
        db, request,
        note_ids=[
            ref[len("note:"):] if isinstance(ref, str) and ref.startswith("note:") else ref
            for ref in (body.evidence or [])
            if isinstance(ref, str)
        ],
    )
    # T-44 消费闭环硬闸：新依据里不得含已消费（已沉淀）的纸条（与 create 同一判据）
    await _reject_consumed_note_refs(db, body.evidence)

    # T-33 锁 = 唯一总闸：加锁项目不接受任何建议变更。409（请求合法，目标当前拒收）
    if insight.target_project_id:
        target = await db.get(Project, insight.target_project_id)
        if target is not None and target.is_locked:
            raise HTTPException(
                status_code=409,
                detail=f"项目「{target.name}」已加锁，不接受任何建议；如需恢复请先解锁",
            )

    if _revision_no_op(insight, body):
        # 幂等：同内容重放不新增版本、不写谱系、也不刷新修订者/时间（无变化 ≠ 一次修订）
        # ★ CR-a：revise 的响应也要注入（同一条纪律 —— 否则"列表 vs 操作后响应"两处值不同）。
        await _inject_live_baseline(db, [insight])
        return InsightReviseResult(changed=False, insight=InsightResponse.model_validate(insight))

    # ① 先把**当前内容**（改前那一版，含当时那一版的依据）全文存档；
    #    版本号 = 当前 revision，note = 这次"为什么改"
    db.add(
        InsightRevision(
            insight_id=insight.id,
            revision=insight.revision or 1,
            title=insight.title,
            rationale=insight.rationale or "",
            risk=insight.risk or "",
            evidence=list(insight.evidence or []),
            confidence=insight.confidence,
            model=insight.model or "",
            writer=insight.writer or "",
            note=note,
        )
    )
    # ② 只覆盖请求里**显式给出**的字段（None = 未提及 → 原值不动；writer 不可改）
    if body.title is not None:
        insight.title = body.title.strip()
    if body.rationale is not None:
        insight.rationale = body.rationale
    if body.risk is not None:
        insight.risk = body.risk
    if body.evidence is not None:
        insight.evidence = list(body.evidence)
    if body.confidence is not None:
        insight.confidence = body.confidence
    if body.model is not None:
        insight.model = body.model.strip()
    # ③④ 版本号 +1 + 最近修订者/时间（与 decided_by/decided_at 同型：naive UTC）
    insight.revision = (insight.revision or 1) + 1
    insight.revised_by = body.by
    insight.revised_at = datetime.utcnow()
    # 状态不变：new 保持 new、snoozed 保持 snoozed（不自动复活打扰，误报比漏报严重）；
    # 只有显式 resurface=true 且 by=human 才允许 snoozed → new
    if body.resurface and insight.state == "snoozed":
        insight.state = "new"
    # ⑤ 决策谱系：改方向也是决策 —— 理由同一条文本进账本（sanitize 由 record_lineage 负责）
    await record_lineage(
        db,
        node_type="revise",
        source_ref=insight.id,
        project_id=insight.target_project_id,
        note=note,
        actor=body.by,
    )
    await db.commit()
    await db.refresh(insight)
    return InsightReviseResult(changed=True, insight=InsightResponse.model_validate(insight))


@router.get("/{insight_id}/revisions", response_model=InsightRevisionList)
async def list_insight_revisions(
    insight_id: str,
    db: AsyncSession = Depends(get_db),
    request: Request = None,
):
    """该建议的历史版本（revision 倒序，最近的一版在最前）。未知名 → 404。

    ⚠️ 敏感隔离阶段 2：普通身份读敏感建议的版本历史 ⇒ **404**，与"建议不存在"逐字
    相同（版本里含当时的全文/依据，绕开列表过滤就能拿到正文）。
    """
    insight = await db.get(Insight, insight_id)
    if not insight or await hidden_insight_ref(db, insight, request):
        raise HTTPException(status_code=404, detail="Insight not found")
    rows = (
        await db.execute(
            select(InsightRevision)
            .where(InsightRevision.insight_id == insight_id)
            .order_by(InsightRevision.revision.desc())
        )
    ).scalars().all()
    return InsightRevisionList(
        items=[InsightRevisionResponse.model_validate(r) for r in rows],
        total=len(rows),
    )
