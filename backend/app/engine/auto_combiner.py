import logging
import random
from datetime import datetime
from typing import Optional
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import load_only
from app.models.note import Note
from app.models.combo import Combo
from app.engine.matcher import cosine_similarity
from app.engine.combiner import combine_with_llm
from app.engine.semantic_dedup import (
    build_note_similarity,
    combo_centroid,
    combo_note_ids,
    find_semantic_duplicate,
    over_day_limit,
    over_note_limit,
    over_round_limit,
)
from app.config import settings
# 敏感隔离（task-18）：自动融合是**身份无关**后台作业 ⇒ 隐藏内容在取数阶段排除。
from app.sensitivity import hidden_project_ref, visible_child_clause, visible_combo_clause

logger = logging.getLogger("tridea.auto_combiner")

# ⚠️ task-8 B（2026-09-26）：真实的「每轮配额」在 `settings.AUTO_COMBO_MAX_PER_ROUND`。
# 这个常量**保留为向后兼容的默认值**（既有测试/调用方直接 import 它），实际取值走
# `_round_limit()` —— 它是「每轮」这一条的单一真相源。
MAX_COMBOS_PER_TRIGGER = 5


def _round_limit() -> int:
    """本轮最多产出几条。真相源 = settings.AUTO_COMBO_MAX_PER_ROUND。

    兼容既有 `MAX_COMBOS_PER_TRIGGER` 常量：settings 值缺失/非法时回落到它，
    **不会因为配置写坏而变成「无上限」**（fail-closed 而不是 fail-open —— 这正是
    task-8 要修的病：原来 9999/99999 那种「假上限」在配置层就 fail-open）。
    """
    value = getattr(settings, "AUTO_COMBO_MAX_PER_ROUND", None)
    if not isinstance(value, int) or value <= 0:
        return max(1, int(MAX_COMBOS_PER_TRIGGER))
    return int(value)


def _normalize_lookup(values) -> set[str]:
    """把 DB 里回读到的 parent_ids 归一化成 str 集合（历史脏数据里可能有非字符串）。"""
    return {str(v) for v in (values or [])}


# ── 语义去重 / 配额闸的装填（task-8 B）─────────────────────────────────────────
# 判据本体在 app/engine/semantic_dedup.py（纯函数、可离线单测）；这里只负责「取一次数、
# 建一次索引」，避免在逐条候选的循环里反复查库。


async def _load_today_created(db: AsyncSession) -> int:
    """今天（UTC 日）已产出多少条 combo —— 每日闸的输入。

    为什么按 UTC 日而不是「最近 24h」：闸的语义是「一天读得完」，与自然日边界对齐更直观、
    也更好向人解释（跨日自动重置）。SQLite 存的是 naive UTC，故比较基准同样用 naive UTC
    （与 `utcnow()` / `datetime.utcnow()` 同口径）。
    """
    start = datetime.utcnow().replace(hour=0, minute=0, second=0, microsecond=0)
    return int(
        await db.scalar(
            select(func.count()).select_from(Combo).where(Combo.created_at >= start)
        )
        or 0
    )


async def _load_semantic_context(db: AsyncSession):
    """一次性装填语义闸所需数据 → `(siblings_by_note, combos_by_id, note_sim)`。

    `siblings_by_note[p]` = 以 `p` 为 parent 的既有活 combo 列表；判重时把候选各 parent
    的 sibling 并起来即可（`find_semantic_duplicate` 是纯函数，不查库）。

    ⚠️ **刻意把 source note 自己的历史 combo 也算进来**（这是实测修正）：老板描述的症状
    就是「同一个念头被反复产出」（单个 note 最高被 66 条 combo 引用），真正的同质对恰恰
    共享 source、只换掉另一侧素材 —— 把 source 排除掉等于把主战场关掉。
    代价是每个候选要扫几十条 sibling，但闸①（质心点积）很便宜，只有它过关才去算闸②。
    """
    # ⚠️ **两张表，别合并**（卡 a0f38f36，用真实数据定下来的）：
    #   · all_combos_by_id —— **展开用**，必须含**非活** combo；
    #   · combo_rows       —— **sibling 池用**，只含活 combo（判重的对手只能是活产物）。
    # 为什么展开不能只查活 combo：活 combo 的 parent 可能是**已被软删**的旧 combo，
    # 只查活集合会让递归静默截断 ⇒ 素材集合塌陷 ⇒ 两条不同的 combo 被当成同一批素材，
    # 命中那条无阈值门的 same_note_set 分支。live 库实测（593 条活）：18 个活 combo 的
    # parent 指向非活 combo；截断造成的素材误伤 35 对；换全量查表后误伤归 0。
    # load_only 必须带 is_active —— 下面要靠它分流出「活 combo（sibling 池）」。
    # 漏了它就会在 async 上下文里访问 c.is_active 触发懒加载，实测直接炸
    # MissingGreenlet: greenlet_spawn has not been called。
    all_combo_rows = list(
        (
            await db.execute(
                select(Combo).options(
                    load_only(Combo.id, Combo.parent_ids, Combo.created_at, Combo.is_active)
                ).where(
                    # 敏感隔离（task-18）：判重池也不吃隐藏组合 —— 隐藏内容不参与任何
                    # 派生决策（否则"可见组合被判成隐藏组合的重复"仍是后台在处理隐藏内容）。
                    visible_combo_clause(),
                )
            )
        ).scalars().all()
    )
    all_combos_by_id = {str(c.id): c for c in all_combo_rows}
    combo_rows = [c for c in all_combo_rows if c.is_active]
    note_rows = list(
        (
            await db.execute(
                select(Note).options(load_only(Note.id, Note.embedding)).where(
                    # ⚠️ 这里**不筛隐藏纸条**：note_sim 只用来算「可见候选集合」的质心与
                    # 相似度，而可见 combo 的祖先链里不会出现隐藏纸条（闭包会把它们隐藏），
                    # 所以隐藏行在正常路径上不参与判定；反过来筛掉它们会让
                    # `combo_note_ids()` 把引用它们的组合展开成空集（fail-closed 过头）。
                    Note.embedding.isnot(None),
                )
            )
        ).scalars().all()
    )
    note_sim = build_note_similarity(note_rows)
    # 索引建在**展开后的 note id** 上，不是直接 parent id —— 这是实测修出来的：
    # 候选 [noteA, Combo1] 与既有 [noteX, Combo1] 的直接 id 交集为空，但两者显然在讲同一批素材。
    # 按直接 id 建索引时实测漏拦（run1 产出 C1 后，run2 立刻走 [source2, C1] 绕过去）。
    siblings_by_note: dict[str, list[Combo]] = {}
    for combo in combo_rows:
        for nid in combo_note_ids(
            combo.parent_ids or [], note_sim=note_sim, combos_by_id=all_combos_by_id
        ):
            siblings_by_note.setdefault(nid, []).append(combo)
    return siblings_by_note, all_combos_by_id, note_sim


async def _load_note_usage(db: AsyncSession) -> dict[str, int]:
    """每个 note 被多少条**活 combo** 引用过 → per-note 配额输入（判据见 `over_note_limit`）。

    ⚠️ 与既有 `_under_limit` 的口径差异（**刻意**）：`_under_limit` 数的是「本进程内本轮已产出的
    条数」（从 0 起），只看**这一轮**；本函数看**库里既有**的条数，才是「每个 note 最多 N 条」
    这句话的字面意思 —— 原来那套跨轮完全不设防，正是「25 个 note 撑起 568 条」的成因之一。
    """
    counts: dict[str, int] = {}
    rows = list(
        (
            await db.execute(
                select(Combo).options(load_only(Combo.id, Combo.parent_ids)).where(Combo.is_active == True)  # noqa: E712
            )
        ).scalars().all()
    )
    for combo in rows:
        for pid in _normalize_lookup(combo.parent_ids):
            counts[pid] = counts.get(pid, 0) + 1
    return counts


def _char_ngram_jaccard(a: str, b: str, n: int = 3) -> float:
    """Character n-gram Jaccard similarity for mixed Chinese/English text."""
    def ngrams(s: str):
        s = s.lower().replace(" ", "")
        return set(s[i:i+n] for i in range(len(s) - n + 1))
    ga = ngrams(a)
    gb = ngrams(b)
    if not ga or not gb:
        return 0.0
    return len(ga & gb) / len(ga | gb)


async def auto_combine(
    source_id: str,
    db: AsyncSession,
    *,
    source_job_id: Optional[str] = None,
    chat_base_url: Optional[str] = None,
    chat_api_key: Optional[str] = None,
    chat_model: Optional[str] = None,
    similarity_threshold: Optional[float] = None,
    dedup_threshold: Optional[float] = None,
    top_k: Optional[int] = None,
    value_threshold: Optional[float] = None,
    max_per_note: Optional[int] = None,
    suggestion_value_threshold: Optional[float] = None,
):
    source = await db.get(Note, source_id)
    # ── 敏感隔离（task-18）：源纸条属于隐藏项目 ⇒ 一条 LLM 都不发 ──────────────────
    # 放在 replay 之前：重放命中虽然不调 LLM，但返回的是隐藏内容派生的 combo，
    # 没有理由让身份无关作业去"处理"它（且 handler 层已先判一次，这里是第三层，
    # 防其他调用方直接调 auto_combine 绕过）。
    if source is not None and await hidden_project_ref(db, source.project_id):
        logger.info(
            "SENSITIVE_SKIP job=auto_combo stage=load_source reason=hidden_project "
            "note_id=%s", source_id[:8],
        )
        return []

    # 重放幂等：同一派生 Job 崩溃重放时，若已为该 Job 创建过 Combo（含已被软删的 inactive），
    # 直接复用其结果，避免随机过程再次运行产生新的不一致结果。
    if source_job_id is not None:
        replay_result = await db.execute(
            select(Combo)
            .where(Combo.source_job_id == source_job_id)
            .order_by(Combo.created_at)
        )
        existing_job_combos = list(replay_result.scalars().all())
        if existing_job_combos:
            logger.info(
                "auto_combine replay for source_job_id=%s: reusing %d existing combos",
                source_job_id, len(existing_job_combos),
            )
            return existing_job_combos

    if (
        not source
        or not source.is_active
        or source.embedding_status != "ready"
        or not source.embedding
    ):
        return []

    # ── 入队即闸（task-8 B）：把「没人读也照跑」挡在最前面，省掉整轮 LLM 调用 ────────
    # 为什么在入队处就判、不只落库处判：daily 闸的语义是「今天读得完」，一旦今天已满，
    # 本轮**一条都不该产**，也就**一句 LLM 都不该发**（省 token、省时间、少一次外部调用）。
    today_created = await _load_today_created(db)
    if over_day_limit(today_created):
        logger.info(
            "Auto-combo 跳过：今日已产出 %s 条，达到每日上限 %s",
            today_created,
            settings.AUTO_COMBO_MAX_PER_DAY,
        )
        return []

    sim_threshold = similarity_threshold if similarity_threshold is not None else settings.AUTO_COMBO_SIMILARITY_THRESHOLD
    dup_threshold = dedup_threshold if dedup_threshold is not None else settings.AUTO_COMBO_DEDUP_THRESHOLD
    # per-note 上限：显式传入优先，但**一律受硬天花板夹逼**（fail-closed）。
    # 为什么需要天花板：schedule_config.auto_combo_max_per_note 的**库默认值**与
    # PUT /api/settings/schedule 的**入参默认值**都是 9999（历史遗留，见
    # app/models/settings.py:32 / app/schemas/settings.py:55；前端 SettingsPage.tsx:44,867
    # 也把它当「无上限」在发）⇒ 只要有人保存过一次设置，配置层就把上限重新变成「无上限」。
    # 天花板取 AUTO_COMBO_MAX_POPULATION：语义是「一个 note 不可能占满整个库」，
    # 是有原理的上界，不是拍的数。这样即使上游送来 9999，执行侧仍然有闸。
    requested_per_note = (
        max_per_note if max_per_note is not None else settings.AUTO_COMBO_MAX_PER_NOTE
    )
    limit_per_note = min(int(requested_per_note), int(settings.AUTO_COMBO_MAX_POPULATION))
    if limit_per_note != int(requested_per_note):
        logger.warning(
            "per-note 上限被天花板夹逼：请求 %s → 实际 %s（= MAX_POPULATION）",
            requested_per_note,
            limit_per_note,
        )
    combo_top_k = top_k if top_k is not None else settings.AUTO_COMBO_TOP_K
    combo_value_threshold = value_threshold if value_threshold is not None else settings.AUTO_COMBO_VALUE_THRESHOLD

    result = await db.execute(
        select(Note).where(
            Note.is_active == True,
            Note.id != source_id,
            Note.embedding_status == "ready",
            Note.embedding.isnot(None),
            # 敏感隔离（task-18）：候选池排除隐藏纸条 —— 否则可见源 + 隐藏候选会把
            # 隐藏正文当 parent 发给 chat LLM（数据出境）。
            visible_child_clause(Note),
        )
    )
    all_notes = result.scalars().all()

    if not all_notes:
        return []

    scored = []
    for note in all_notes:
        if not note.embedding:
            continue
        sim = cosine_similarity(source.embedding, note.embedding)
        if sim > sim_threshold:
            scored.append((note, sim))

    if not scored:
        return []

    scored.sort(key=lambda x: x[1], reverse=True)
    top_candidates = [n for n, _ in scored[:combo_top_k]]

    # ── 装填各种闸（task-8 B，各只查一次库）────────────────────────────────────
    note_usage = await _load_note_usage(db)
    # all_combos_by_id 含非活 combo —— 展开必须用它，见 _load_semantic_context 的说明。
    siblings_by_note, all_combos_by_id, note_sim = await _load_semantic_context(db)
    # per-note 配额从「库里既有条数」起算（不是从 0 起）—— 见 _load_note_usage 的口径说明。
    # 覆盖 source note 自身，使「本轮再产几条」不会突破它的历史配额。
    existing_combo_count_per_note: dict[str, int] = dict(note_usage)
    created_today = await _load_today_created(db)

    result = await db.execute(
        select(Combo).where(
            Combo.is_active == True,
            # 敏感隔离（task-18）：既有 combo 池排除隐藏组合（**传递闭包**：任一祖先
            # 纸条属于隐藏项目即隐藏）。否则融合 / 升级会把隐藏 combo 的正文当 parent
            # 发给 LLM（`_make_combo` 的两条 LLM 路：新融合 + combo×combo 升级）。
            visible_combo_clause(),
        )
    )
    existing = list(result.scalars().all())

    similar_note_ids = [n.id for n, _ in scored[:10]]
    context_result = await db.execute(
        select(Combo).where(
            Combo.is_active == True,
            # `context_combos` 会作为 context 原样进 prompt ⇒ 同样排除隐藏组合。
            visible_combo_clause(),
        ).order_by(Combo.value_score.desc()).limit(100)
    )
    all_combos = list(context_result.scalars().all())
    relevant = []
    for combo in all_combos:
        if any(pid in similar_note_ids for pid in combo.parent_ids):
            relevant.append(combo)
    context_combos = sorted(relevant, key=lambda c: c.value_score, reverse=True)[:5]

    existing_pairs: set[tuple[str, ...]] = set()
    for combo in existing:
        if len(combo.parent_ids) >= 2:
            existing_pairs.add(tuple(sorted(combo.parent_ids)))

    # ⚠️ per-note 配额已在上面（top_candidates 之后）从**库里既有条数**初始化，
    # 这里不再从 0 重建 —— 老代码在本进程内计数，跨轮完全不设防，
    # 正是「25 个 note 撑起 568 条」的成因之一（task-8 B 修的就是这个）。
    # 判据本体在 semantic_dedup.over_note_limit（纯函数），这里只留一个薄封装名，
    # 让既有调用点与注释保持不变。

    created = []
    upgrades_created = []  # 升级产出走独立计数，不挤占新融合配额（A 路独立配额）
    # 语义去重命中记录（结构化，供 job result / 测试断言；**不入库**）
    semantic_skipped: list[dict] = []
    # 「每日上限已到」只打一次日志（否则每个候选刷一行）
    _day_limit_logged: dict[str, bool] = {}

    def _under_limit(ids: list[str]) -> bool:
        return over_note_limit(existing_combo_count_per_note, ids, limit_per_note) is None

    async def _make_combo(parents: list, is_upgrade: bool = False) -> bool:
        nonlocal existing, created_today
        # 升级走独立配额（MAX_COMBO_UPGRADE_PER_TRIGGER，在 Phase 3 控制），不挤占新融合配额
        if not is_upgrade and len(created) >= _round_limit():
            return False
        ids = [p.id for p in parents]
        parents_ids_set = set(ids)  # 升级场景下，dedup 要跳过 parents 自身（源 combo 本就是融合材料）
        sorted_ids = tuple(sorted(ids))
        if sorted_ids in existing_pairs:
            return False
        if not _under_limit(ids):
            return False
        if len(existing) >= settings.AUTO_COMBO_MAX_POPULATION:
            logger.warning(f"Population {len(existing)} >= max {settings.AUTO_COMBO_MAX_POPULATION}")
            return False
        # ── 每日闸（跨轮次，task-8 B）：今天满了，本轮一条都不再产 ──────────────
        if over_day_limit(created_today):
            if not _day_limit_logged.get("done"):
                _day_limit_logged["done"] = True
                logger.info(
                    "Auto-combo 停止产出：今日已达上限 %s（剩余候选不再调用 LLM）",
                    settings.AUTO_COMBO_MAX_PER_DAY,
                )
            return False
        # ── 语义去重闸（task-8 B）：**在调用 LLM 之前**判，命中就一条 token 都不花 ──
        parent_id_strs = [str(x) for x in ids]
        # 索引以**展开后的 note** 为准（见 _load_semantic_context 的说明）
        new_note_ids = combo_note_ids(
            parent_id_strs, note_sim=note_sim, combos_by_id=all_combos_by_id
        )
        sibling_pool: dict[str, Combo] = {}
        for nid in new_note_ids:
            for sibling in siblings_by_note.get(nid, ()):
                sibling_pool[str(sibling.id)] = sibling
        if sibling_pool and new_note_ids:
            new_centroid = combo_centroid(
                parent_id_strs, note_sim=note_sim, combos_by_id=all_combos_by_id
            )
            dup, twin = find_semantic_duplicate(
                parent_id_strs,
                new_centroid=new_centroid,
                new_note_ids=new_note_ids,
                siblings=sibling_pool.values(),
                note_sim=note_sim,
                combos_by_id=all_combos_by_id,
            )
            if dup is not None:
                logger.info(
                    "Auto-combo 语义去重命中：%s 与既有 %s 同质（质心 %.3f / 另一侧 %.3f，阈值 %.2f/%.2f），跳过且未调用 LLM",
                    " + ".join(x[:8] for x in parent_id_strs),
                    str(dup["duplicate_of"])[:8],
                    dup["centroid_cosine"],
                    dup["other_parent_cosine"],
                    dup["centroid_threshold"],
                    dup["diversity_threshold"],
                )
                semantic_skipped.append(dup)
                return False
        try:
            result_data = await combine_with_llm(
                parents,
                chat_base_url=chat_base_url,
                chat_api_key=chat_api_key,
                chat_model=chat_model,
                context_combos=context_combos,
                fusion_mode=settings.DEFAULT_FUSION_MODE,
            )
            content = result_data.get("content", "")
            if not content:
                return False
            if len(content) > settings.AUTO_COMBO_MAX_CONTENT_LENGTH:
                content = content[:settings.AUTO_COMBO_MAX_CONTENT_LENGTH]
            # dedup 检测：记录被新 combo 替代的候选，但不立即软删——等新 combo 确定入库再删
            # 否则若新 combo 因 value 没过阈值被丢弃，旧 combo 已删则库净亏
            supersede_targets: list[Combo] = []
            if dup_threshold < 1.0:
                for c in existing:
                    if not c.is_active:
                        continue
                    # 升级场景：dedup 跳过 parents 自身——源 combo 本就是融合材料，不该被判为重复
                    if is_upgrade and c.id in parents_ids_set:
                        continue
                    if _char_ngram_jaccard(content, c.content) > dup_threshold:
                        new_score = result_data.get("value_score", 0)
                        if new_score > (c.value_score or 0):
                            supersede_targets.append(c)
                            continue
                        logger.info(f"Content dedup: new not better than existing {c.id[:8]} (skipping)")
                        return False
            value = result_data.get("value_score", 0)
            # ── 阈值按产出类型分（task-8 B / Lead 实测约束）────────────────────
            # 「对现有项目提优化建议」(suggestion) 的 novelty 天然低于「凭空造新产品」：
            # task-9 真机 A/B 同一组输入，value 从 0.62 掉到 0.51。若共用一条线，
            # 结果必然是「建议类被系统性筛光、新产品类继续通过」—— 正是要修的分布。
            # ⚠️ 判据用 `suggestion_type`，**不是** `source`（2026-09-26 实测纠错）：
            # `source` 的白名单是 {synergy, contrast, extension, transformation}
            # （combiner.ComboGenerationResult.normalize_score），写 `"suggestion"` 会被**静默归一化**
            # 成 `"synergy"` ⇒ 用 source 判类型的分支是**死代码**，建议类永远拿不到自己的阈值。
            # `suggestion_type`（"project_optimization" | "new_idea"）是 task-9 为「识别建议」专建的字段，
            # 不参与归一化；老路径（未注入项目清单）为 None ⇒ 天然走新产品阈值，逐字不变。
            if result_data.get("suggestion_type"):
                effective_value_threshold = (
                    suggestion_value_threshold
                    if suggestion_value_threshold is not None
                    else settings.AUTO_COMBO_VALUE_THRESHOLD_SUGGESTION
                )
            else:
                effective_value_threshold = combo_value_threshold
            if value >= effective_value_threshold:
                # level 只累加已有 Combo 的层级，Note 不贡献（Note 不是 combo）
                # fusion 阶段把 Combo 塞进 parents 时，其 combo_level 已是上一轮融合层级
                parent_levels = [getattr(p, "combo_level", 0) for p in parents if isinstance(p, Combo)]
                combo_level = (max(parent_levels) if parent_levels else 0) + 1
                combo = Combo(
                    content=content,
                    content_en=result_data.get("content_en", ""),  # v3.0: 写入英文版本
                    parent_ids=ids,
                    combo_level=combo_level,
                    value_score=value,
                    combo_type="auto",
                    source=result_data.get("source", "synergy"),
                    source_job_id=source_job_id,
                    category=result_data.get("category", "practical"),
                    practicality_score=result_data.get("practicality_score", 0.5),
                    tags=result_data.get("tags", []),
                    score_breakdown=result_data.get("score_breakdown", {}),
                    score_version=2,
                    rescore_status="success",
                    rescored_at=datetime.utcnow(),
                )
                db.add(combo)
                await db.flush()
                # ⚠️ **本轮刚产出的 combo 必须立刻进 sibling 索引** —— 否则语义闸只挡得住
                # 「跨轮重复」，挡不住**同一轮内的同质**，而后者才是实测症状：
                # 一次 job 产出 5 条，全是同一个念头（[源, e1] / [源, e2] …，e_i 两两等价）。
                # 索引是进程内的，不回写 DB；下一轮重新装填时这些 combo 已在库里，自然生效。
                all_combos_by_id[str(combo.id)] = combo
                for nid in combo_note_ids(
                    combo.parent_ids or [], note_sim=note_sim, combos_by_id=all_combos_by_id
                ):
                    siblings_by_note.setdefault(nid, []).append(combo)
                # 注意：此处用 append 原地修改，依赖外层 auto_combine 的闭包可见 upgrades_created。
                # 若以后改成赋值（upgrades_created = upgrades_created + [combo]）会触发 nonlocal 缺失报错，需同步加 nonlocal 声明。
                (upgrades_created if is_upgrade else created).append(combo)
                existing_pairs.add(sorted_ids)
                existing.append(combo)
                # 库自清理：新 combo 已确定入库，软删被它替代的低质量旧 combo
                # 不增 token（dedup 本就在跑），低质量自动被淘汰
                for old in supersede_targets:
                    old.is_active = False
                    logger.info(
                        f"Combo replace: new {combo.id[:8]} ({value:.2f}) supersedes old {old.id[:8]} ({old.value_score or 0:.2f})"
                    )
                # 计数只记 **Note** id（本 dict 的语义是「每个 Note 被融合了多少次」）；
                # Combo 不参与 per-note 限流，避免污染下一轮 _under_limit 的查询。
                # task-8 B：字典现在**从库里既有条数起算**（见 _load_note_usage），
                # 所以这里的 +1 就是「这一轮又给它加了一条」，跨轮累计生效。
                for pid in ids:
                    if pid in existing_combo_count_per_note or any(
                        isinstance(p, Note) and p.id == pid for p in parents
                    ):
                        existing_combo_count_per_note[pid] = existing_combo_count_per_note.get(pid, 0) + 1
                # 每轮 / 每日计数（每日计数是**跨轮**闸的输入）
                created_today += 1
                # ── 【预留钩子位：task-9 A 部分】（2026-09-26 与 Lead 约定）────────────
                # 位置固定在 db.add(combo) + await db.flush() **之后**：flush 后才有 id
                # （建议侧的幽灵来源守卫要拿 id 去查 combo 真实存在），且同事务一起提交/回滚。
                # 接入时在此加 3 行：
                #     from app.services.combo_suggestions import maybe_emit_suggestion
                #     await maybe_emit_suggestion(db, combo=combo, merged=result_data)
                # 对 B 部分（本卡）零影响：suggestions_enabled() 默认 False ⇒ 立即 return None，
                # 内部异常全吞。**注意：不要把 db.add / await db.flush() 的相对顺序挪走**，
                # 挪了钩子就拿不到 id。
                logger.info(f"Auto-combo Lv{combo_level} ({len(ids)}-way): {' + '.join(i[:8] for i in ids)} = {value:.2f}")
                return True
        except ValueError as e:
            logger.warning(f"Auto-combo rejected for {ids}: {e}")
            return False
        except Exception as e:
            # 数据库异常会使当前事务进入 failed 状态；回滚后终止本次触发，
            # 不继续使用已回滚/过期的 ORM 对象。
            await db.rollback()
            logger.exception(f"Auto-combo transaction failed for {ids}")
            raise
        return False

    for candidate in top_candidates:
        pair = sorted_ids = tuple(sorted([source_id, candidate.id]))
        if pair in existing_pairs:
            continue
        if not _under_limit([source_id, candidate.id]):
            continue
        if len(existing) >= settings.AUTO_COMBO_MAX_POPULATION:
            break
        await _make_combo([source, candidate])

    if len(top_candidates) >= 3 and len(existing) < settings.AUTO_COMBO_MAX_POPULATION:
        group_size = min(random.randint(3, 4), len(top_candidates))
        group = [source] + random.sample(top_candidates, group_size - 1)
        await _make_combo(group)

    if len(existing) < settings.AUTO_COMBO_MAX_POPULATION:
        source_similar_ids_set = set(similar_note_ids)
        # C: 选 Combo 不再只看「parent_ids 含相似 Note」的硬过滤——
        # 改成按 value_score + 相关性加权（相关 +0.2）排序取 top N 候选，
        # 让高价值 Combo 即使不相关也有机会被融合升级，相关又高价值的优先
        created_ids = {c.id for c in created}
        fusion_candidates = sorted(
            (c for c in existing if c.id not in created_ids and c.is_active),
            key=lambda c: c.value_score + (0.2 if any(pid in source_similar_ids_set for pid in c.parent_ids) else 0),
            reverse=True,
        )
        fusion_tried = 0
        for combo in fusion_candidates:
            if len(existing) >= settings.AUTO_COMBO_MAX_POPULATION:
                break
            # _under_limit 只查 Note id 的融合次数；Combo 不参与 per-note 限流
            if len(combo.parent_ids) + 1 <= 4 and _under_limit([source_id]):
                fusion_tried += 1
                if fusion_tried > 10:
                    break
                await _make_combo([source, combo])

    # ── Phase 2: Random old notes as centers ──
    if len(existing) < settings.AUTO_COMBO_MAX_POPULATION:
        all_notes_with_source = list(all_notes) + [source]
        old_pool = [n for n in all_notes if n.id != source_id]
        random.shuffle(old_pool)
        for old_center in old_pool[:1]:
            if len(existing) >= settings.AUTO_COMBO_MAX_POPULATION:
                break
            old_scored = []
            for note in all_notes_with_source:
                if note.id == old_center.id or not note.embedding:
                    continue
                sim = cosine_similarity(old_center.embedding, note.embedding)
                if sim > sim_threshold:
                    old_scored.append((note, sim))
            if not old_scored:
                continue
            old_scored.sort(key=lambda x: x[1], reverse=True)
            old_candidates = [n for n, _ in old_scored[:combo_top_k]]
            old_similar_ids = {n.id for n, _ in old_scored[:10]}

            for candidate in old_candidates:
                if len(existing) >= settings.AUTO_COMBO_MAX_POPULATION:
                    break
                pair_ids = tuple(sorted([old_center.id, candidate.id]))
                if pair_ids in existing_pairs:
                    continue
                await _make_combo([old_center, candidate])

            if len(old_candidates) >= 3 and len(existing) < settings.AUTO_COMBO_MAX_POPULATION:
                group_size = min(random.randint(3, 4), len(old_candidates))
                group = [old_center] + random.sample(old_candidates, group_size - 1)
                await _make_combo(group)

            if len(existing) < settings.AUTO_COMBO_MAX_POPULATION:
                # C: 同 Phase 1c——按 value_score + 相关性加权排序取候选，不做硬过滤
                created_ids = {c.id for c in created}
                fusion_candidates = sorted(
                    (c for c in existing if c.id not in created_ids and c.is_active),
                    key=lambda c: c.value_score + (0.2 if any(pid in old_similar_ids for pid in c.parent_ids) else 0),
                    reverse=True,
                )
                fusion_tried = 0
                for combo in fusion_candidates:
                    if len(existing) >= settings.AUTO_COMBO_MAX_POPULATION:
                        break
                    # _under_limit 只查 Note id 的融合次数；Combo 不参与 per-note 限流
                    if len(combo.parent_ids) + 1 <= 4 and _under_limit([old_center.id]):
                        fusion_tried += 1
                        if fusion_tried > 10:
                            break
                        await _make_combo([old_center, combo])

    # ── Phase 3: Combo×Combo 升级（纯组合间融合成更高 lv）──
    # A 路：独立配额优先触发，不挤占新融合配额；无匹配候选时不花 token
    # 匹配条件：同层级（差≤1）+ 合并后 parent_ids 去重 ≤4 + 内容 n-gram 相似度 > 阈值
    # 升级成功后软删两个源 Combo，库不膨胀
    upgrades_done = 0
    upgrade_budget = settings.MAX_COMBO_UPGRADE_PER_TRIGGER
    if upgrade_budget > 0:
        # 升级产出的 combo 也不该再被升级（避免当 trigger 链式升级）
        done_ids = {x.id for x in created} | {x.id for x in upgrades_created}
        active_combos = [c for c in existing if c.is_active and c.id not in done_ids]
        # 候选对：按 (相似度, 平均 value) 降序，挑最值得升级的一对
        upgrade_candidates: list[tuple[float, float, Combo, Combo]] = []
        for i, c1 in enumerate(active_combos):
            for c2 in active_combos[i + 1:]:
                # 条件1：合并后 parent 去重 ≤4
                merged_parents = set(c1.parent_ids) | set(c2.parent_ids)
                if len(merged_parents) > 4:
                    continue
                # 条件2：不看层级差——升级关键是内容相似度而非等级对齐
                # lv1 也能和 lv3 升级，只要内容 n-gram 相似（条件3）且 parent 合并不超 4（条件1）
                # 条件3：内容 n-gram 相似度（复用 dedup 阈值）
                sim = _char_ngram_jaccard(c1.content, c2.content)
                if sim <= dup_threshold:
                    continue
                avg_value = ((c1.value_score or 0) + (c2.value_score or 0)) / 2
                upgrade_candidates.append((sim, avg_value, c1, c2))

        upgrade_candidates.sort(key=lambda x: (x[0], x[1]), reverse=True)

        for sim, avg_value, c1, c2 in upgrade_candidates:
            if upgrades_done >= upgrade_budget:
                break
            # 两源都还活着（前一轮可能被其他升级软删了）
            if not c1.is_active or not c2.is_active:
                continue
            # 升级走独立配额，不挤占新融合；parents 是 [c1, c2] 两个 Combo 对象
            made = await _make_combo([c1, c2], is_upgrade=True)
            if made:
                # 升级成功后软删两个源 Combo（库自清理，不膨胀）
                c1.is_active = False
                c2.is_active = False
                upgrades_done += 1
                logger.info(
                    f"Combo upgrade Lv{c1.combo_level}+Lv{c2.combo_level} (sim={sim:.2f}): "
                    f"{c1.id[:8]} + {c2.id[:8]} -> merged"
                )

    await db.commit()
    produced = created + upgrades_created
    # ⚠️ 返回值**必须保持 list**（既有调用方与测试都在用 len()/迭代，job result 的
    # created=len(combo_ids) 也依赖它）。诊断信息挂在 list 的属性上，既不破坏既有契约，
    # 又能被需要的一方取到：getattr(produced, "auto_combo_diagnostics", {})。
    try:
        produced.auto_combo_diagnostics = {  # type: ignore[attr-defined]
            "semantic_skipped": semantic_skipped,
            "created_today": created_today,
            "day_limit": settings.AUTO_COMBO_MAX_PER_DAY,
            "round_limit": _round_limit(),
            "note_limit": limit_per_note,
            "population_limit": settings.AUTO_COMBO_MAX_POPULATION,
        }
    except Exception:  # pragma: no cover - 诊断绝不影响主流程
        pass
    return produced
