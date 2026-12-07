"""combo A：把「融合产物」落成 insights 建议卡（引用通道）。

## 为什么选 insights 而不是 tasks（Lead 已批准，理由存档）

1. **通道早就建好了**：`models/insight.py:34` 的注释原文就是「强制 evidence：引用
   note/combo/spec/task id」—— `insights.evidence` 的**设计契约**里白纸黑字写着可以引用 combo，
   只是实现侧从未接过（`grep` 全仓：`api/insights.py` 对 combo 的引用 **0 命中**）。
2. **天然带「先建议、后裁决」**：老板原话是「生产有用的**建议**」，且他当下的痛点是
   「一直等老板确认（**导致堆积任务卡**）」。直接把 combo 倒进 tasks = 制造老板明确抱怨的那种堆积。
3. **保留升级路径**：`POST /api/insights/{id}/adopt` 一键变任务卡（`source=insight:<id>`，
   项目继承 `target_project_id`）。两条通道是**串联**不是二选一：
   **combo → 建议 →（采纳）→ 任务**。

## 两条自我保证（不指望端点兜底）

### ① 写入前必须自证 combo 真实存在
门禁探针实测（`X:/Workspace/_audit/scratch/probe_gate_combo_evidence.py`）：

    T1 evidence=["combo:<不存在的 id>"] → 201   ← 端点**不校验** combo 存在性
    T5 evidence=["note:<已消费>"]       → 422   ← note 侧有回归守卫

即 `POST /api/insights` 对 `note:` 前缀做存在性+消费检查，对其它前缀（含 `combo:`）**原样放行**。
⇒ 如果本模块不自己查一次，就能把**幽灵来源**写进建议卡（卡片指向一个不存在的 combo，事后无从追溯）。
**故：`_assert_combo_exists()` 是写入的硬前置**，并有对应测试（引用不存在 ⇒ 我方拒绝）。

### ② 门禁关时一律不写
`maybe_emit_suggestion()` 的**第一行**就是开关判据；关闭时**零副作用**（不查库、不建卡）。
这保证本次上线**不改变任何既有行为** —— 融合做了什么，仍只做什么。
"""

from __future__ import annotations

import logging
import os
from typing import Optional, Sequence

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.engine.project_context import (
    SUGGESTION_TYPE_NEW,
    SUGGESTION_TYPE_PROJECT,
    verdict,
)
from app.models.combo import Combo
from app.models.insight import Insight
from app.models.note import Note
from app.models.project import Project

logger = logging.getLogger("tridea.combo_suggestions")

#: 落库建议卡的 `writer`。用独立 actor 名，便于事后按来源统计
#: （与上游链路的 `agent:upstream-check` 同风格）。
SUGGESTION_WRITER = "agent:combo-suggester"

#: 建议卡标题上限 —— `insights.title` 是 `VARCHAR(200)`（`models/insight.py:32`）。
#: SQLite 不强制长度，但换严格库会报错；写入侧按列宽截断是唯一防线。
TITLE_MAX = 200

#: `kind` 值。⚠️ 依赖 `constants.INSIGHT_KINDS` 已含 "suggestion"
#: （本卡新增，见 `constants.py`；未加时 `POST /api/insights` 会 422）。
SUGGESTION_KIND = "suggestion"


def suggestions_enabled() -> bool:
    """建议落库开关（**默认关**）。

    与 `tasks_ext._second_check_required()` 同法：env 优先，回落 settings。
    **默认关是硬要求** —— 打开会改变融合链路的副作用（多写建议卡），
    必须在显式开启后才生效，否则本次改动就不是「零行为变更」了。
    """
    raw = os.environ.get("TRIDEA_COMBO_SUGGESTIONS")
    if raw is not None:
        return raw.strip().lower() in ("1", "true", "yes", "on")
    from app.config import settings

    return bool(getattr(settings, "combo_suggestions_enabled", False))


def _short(text: str, limit: int) -> str:
    v = (text or "").strip().replace("\n", " ")
    return v if len(v) <= limit else v[: limit - 1] + "…"


def _project_block(items: Sequence[dict]) -> str:
    """把项目档案压成建议正文用的短块（**不进 prompt**，只进 rationale 供人读）。"""
    lines = []
    for p in items[:12]:
        slug = p.get("slug") or p.get("name") or "(未命名)"
        direction = (p.get("direction") or "（未填写）").strip()
        lines.append(f"- {slug}｜{direction}")
    return "\n".join(lines)


async def _assert_combo_exists(db: AsyncSession, combo_id: str) -> None:
    """自证 combo 真实存在（见模块 docstring ①）。**不存在 ⇒ 我方拒绝写**。

    注意：这**不是**为了补端点的漏，而是本模块自己的前置条件 ——
    端点对 `combo:` 前缀不校验（实测 T1=201），事实由写入方掌握。
    """
    exists = await db.scalar(select(Combo.id).where(Combo.id == combo_id).limit(1))
    if not exists:
        raise ValueError(f"suggestion source combo not found: {combo_id}")


def build_evidence(combo_id: str, note_ids: Sequence[str]) -> list[str]:
    """组装 evidence（**引用通道的载体**）。

    · `combo:<产物 id>` —— 老板要的「引用」：这张建议是哪条融合产物提的；
    · `note:<素材 id>` —— 素材来源；**同时兼作回归守卫**：
      端点对 `note:` 前缀会做「已消费 ⇒ 422」检查（实测 T5/T5b），
      所以带 note 引用可以顺带获得一层「已沉淀素材不得再生成新建议」的保护。

    去重且保序；**只收非空**。
    """
    out: list[str] = []

    def _add(prefix: str, raw) -> None:
        # ⚠️ 判空必须针对**原始值**，不能针对拼好的字符串。
        # 这里被自己的回归测试连抓两次：
        #   1次：空串/None 直接拼进去 ⇒ `note:` / `note:None`；
        #   2次：只判“拼好的字符串非空” ⇒ `note:   ` 仍然漏网
        #        （因为 "note:   ".strip() == "note:" 是真值，前缀把空值掩护了）。
        # 这些都是**指向不存在对象的悬空引用**；端点会对 note: 前缀查存在性，
        # 一条这种垃圾就能让整条建议 422（卡静默落不了库）。
        if not raw:
            return
        val = str(raw).strip()
        if not val:
            return
        ref = "%s:%s" % (prefix, val)
        if ref not in out:
            out.append(ref)

    # ① 产物本身（老板要的「引用」：这张建议是哪条融合产物提的）
    _add("combo", combo_id)
    # ② 素材来源（兼作回归守卫：端点对 note: 会做「已消费 ⇒ 422」检查，
    #    实测 T5/T5b）。⚠️ parent_ids 里**混着 note 与 combo id**，故本函数不猜类型：
    #    只收调用方传入、**已确认是 Note** 的那些（宁可少写，不写错的来源）。
    for nid in note_ids or []:
        _add("note", nid)
    return out


async def emit_suggestion(
    db: AsyncSession,
    *,
    combo: Combo,
    project: Project,
    rationale: str,
    title: str,
    confidence: float,
    note_ids: Sequence[str],
    model: str,
) -> Optional[Insight]:
    """写一张 `kind="suggestion"` 的建议卡并返回它（调用方负责 commit）。

    前置：调用方已确认 `suggestions_enabled()` 且判据为 accept。
    本函数**只 add + flush**，不 commit —— 事务边界留给调用方（与 `auto_combiner` 同一事务，
    成功一起成功、回滚一起回滚）。
    """
    await _assert_combo_exists(db, combo.id)

    insight = Insight(
        kind=SUGGESTION_KIND,
        target_project_id=project.id,
        related_project_ids=[],
        title=_short(title, TITLE_MAX),
        rationale=rationale,
        evidence=build_evidence(combo.id, note_ids),
        risk="",
        risk_level="low",
        effort="",
        state="new",
        writer=SUGGESTION_WRITER,
        model=model or "unknown",
        confidence=float(confidence),
    )
    db.add(insight)
    await db.flush()
    logger.info(
        "combo suggestion: %s -> project %s (conf=%.2f)",
        combo.id[:8], project.slug, confidence,
    )
    return insight


async def maybe_emit_suggestion(
    db: AsyncSession,
    *,
    combo: Combo,
    merged: Optional[dict] = None,
) -> Optional[Insight]:
    """融合产物落库后的**唯一入口**（未来由 `auto_combiner._make_combo()` 调用）。

    返回：写了就返回 Insight，没写返回 None（**所有「不写」的分支都静默返回 None**，
    绝不让建议链路的问题影响融合主流程 —— 建议是增益，不是主产出）。

    `merged` 是 LLM 的原始返回（含 `suggestion_type` / `match_confidence` /
    `target_project_slug` / `suggestion_title` / `suggestion_rationale`）。缺省 = 老数据形态，不写。
    """
    if not suggestions_enabled():
        return None
    if combo is None or merged is None:
        return None

    st = merged.get("suggestion_type")
    conf = merged.get("match_confidence")
    slug = (merged.get("target_project_slug") or "").strip()

    if verdict(conf, st, slug) != "accept":
        return None

    project = await db.scalar(select(Project).where(Project.slug == slug).limit(1))
    if project is None or project.is_locked:
        # 加锁项目不接受建议（与 `api/insights.py:215-221` 的 409 同义）；
        # slug 查不到 ⇒ 模型编的项目名，丢弃（防幽灵归属）。
        return None

    # 素材 note id：`parent_ids` 里**混着 note 与 combo id**，必须查一次库把 Note 挑出来
    # （放这里而不是让调用方传：钩子才能保持一行，且判据只此一处）。
    parents = [p for p in (getattr(combo, "parent_ids", None) or []) if p != combo.id]
    note_ids: list[str] = []
    if parents:
        rows = await db.execute(select(Note.id).where(Note.id.in_(parents)))
        note_ids = [r for r in rows.scalars().all()]

    try:
        return await emit_suggestion(
            db,
            combo=combo,
            project=project,
            title=merged.get("suggestion_title") or f"优化建议：{project.slug}",
            rationale=(merged.get("suggestion_rationale") or combo.content or "")[:4000],
            confidence=float(conf),
            note_ids=note_ids,
            model=str(merged.get("_model") or merged.get("model") or "unknown"),
        )
    except ValueError as exc:
        # 幽灵 combo / 其它前置不满足 ⇒ 不写，但绝不打断融合主流程。
        logger.warning("combo suggestion skipped: %s", exc)
        return None
