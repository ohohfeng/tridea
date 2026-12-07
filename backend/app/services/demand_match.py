"""combo 最小闭环（B）—— **按语义需求**从素材库检索候选方案（纯检索，零迁移）。

## 它补的是哪一环（老板初衷的第 1~3 条）

「触发用户主动提出要做什么类型的项目，ai 再去 combo 素材库里找」
—— **不是自动生成项目，而是根据用户需要来匹配**。

现有 GET /api/search 是**纯关键词包含**（app/api/search.py::_match：q in text），
对「我想做个能自动整理会议纪要的工具」这类需求基本无效 —— 用户不会用素材库里的原词。
本模块补的就是**语义**这一环。第 4 条（网络搜索新技术栈）**明确不在本模块**（另卡）。

## 路线：B1「纸条向量优先」—— 零迁移、不加列

    需求文本 -> embed() -> 与**有向量的活跃纸条**比余弦 -> 取命中纸条
            -> 沿 combo 的 parent_ids 取出「直接由该纸条产出的 combo」 -> 组装候选

为什么是这条：

* **零迁移**：不给 combos 加 embedding 列 => 不需要授权动作
  （生产库结构性变更属 policy.authorized_actions 的 prod_db_migration，要老板授权）；
* 走的正是老板说的那条路「**纸条属于用户平时积累的需求**」=> 从纸条出发天然贴近初衷；
* combo 通过 parent_ids **回溯得到**，素材库没有被绕过，只是先经纸条这层「需求索引」。

口径是 **parent_ids 直接包含**（不递归展开 combo 链）：

* 「这条 combo 就是由你命中的那张纸条**直接**产出的」—— 一句话讲得清、可核对；
* 递归展开会把「含该纸条的 combo 的**下游** combo」也算进来，来源关系变成一句讲不清的话。

⚠️ **这条口径的一个必须讲清的推论**（写测试时实测撞到的）：
「不递归」说的是**展开方式**，不是「下游产物一律排除」。多条命中的情况下，
若某 combo 的直接 parent 里**有一张本身就是命中纸条**，它就**是**候选 ——
哪怕它同时也是别的候选的下游。实测构造：`downstream = [direct_combo, peer]`，
`peer` 自己也是强命中 ⇒ `downstream` 经 `peer` 直接命中而入选（这是**对的**，
因为「它直接用了 peer 这张纸条」是事实）。所以判据是**逐纸条看直接 parent**，
不是「这张 combo 在链上的位置」。写测试时别把 `peer` 随手设成与需求无关的向量 ——
那会让这条断言以**错误的原因**变绿。

## 三条诚实边界（硬要求，逐条有机械断言，见 tests/test_combo_demand_match.py）

**① 覆盖率必须如实标注。** 第一版只能匹配到**有向量**的纸条。
实测（容器内 API，2026-09-28）：活跃纸条 **47** 张，其中有向量 **25** 张
=> 搜索面只有一半多一点。返回体的 coverage 给出 25/47 与一句
「其余 22 张没有向量、本次匹配看不到它们」，否则读者会把**覆盖不足**误读成**素材库里没有**。

**② 「没找到」与「找到但相关度低」必须可分。** status 四值互斥：

    matched       达到强阈值 => 真匹配
    low_relevance 有命中但全低于强阈值 => 相关度低（要人来判）
    no_match      连弱阈值都没过 => 没找到
    unavailable   **检索没跑成**（无 provider / 调用失败 / 索引为空 / 维度不符）

第四条是刻意加的：**绝不把「检索不到」糊进「没找到」**（那是本仓一贯反对的糊状态）。

**③ 不许编造。** 本模块**一次 chat 调用都不发** —— budget.chat_calls == 0 是响应里的
机械事实（不靠自觉）。候选内容**逐字来自 combos 表**，每条都带 combo_id，
可用 GET /api/combos/{id} 回读核对。

**④ 候选只在 `matched` 时给**（`low_relevance` / `no_match` / `unavailable` 一律 `candidates=[]`）。
理由见 match_demand 里那段长注释：把弱相关命中的 combo 当候选倒出来 = **把弱相关伪装成匹配**。
最接近的纸条与相似度仍在 `notes_considered` 里（信息不毁），只是**不冒充分案**。

## 阈值不是拍的（实测标定，2026-09-28，容器内 25 张 ready 纸条上跑的）

    需求（真实语义需求）                           top1 余弦   库里到底有没有对应纸条
    「怎么让 AI 拥有长期记忆」                       0.863     有（「我还在想怎么让ai拥有记忆」）
    「清理 tridea 自动生成的低质量组合」               0.839     有
    「帮我管理各种 LLM 平台的 API key，一键复制」       0.799     有
    「自动同步多个 AI 编程软件的 skill 技能」           0.749     有
    「让 AI 编程前先搜索最新最稳定的技术栈」             0.736     有
    「我想做个能自动整理会议纪要的工具」                0.636     **没有**
    「做一个团队待办事项管理工具，支持看板」             0.614     **没有**
    「记录健身训练和饮食热量的 App」                   0.540     **没有**
    「量子纠缠烤箱的傅里叶变换」（对照·无意义）           0.382     **没有**

**必须如实说的关键事实**：bge-m3 在这批纸条上把余弦压得很紧（0.38~0.86），
**库里没有对应纸条的需求照样能拿到 0.61** => 单一绝对阈值**无法**干净分开「相关 / 不相关」。
所以这里用**双阈值 + 三态**，而不是把一条线当判决：

* min_similarity = 0.55（弱线）：低于它不算命中 —— 实测挡住 0.382 ~ 0.540 那一档；
* strong_similarity = 0.65（强线）：达到它才算「真匹配」，否则归 low_relevance
  —— 实测 0.65 以上全是真命中；而 0.61 / 0.636 那两例（库里确实没有）会如实落在 low_relevance。

**这不是「分得干净」，是「分得不干净时如实报第二档」** —— 宁可说「相关度低、请人工判」，
也不假装 0.61 就是匹配。两条线都可由调用方覆盖（min_similarity / strong_similarity）。

## 已知边界与规模上限（不要当成它没有）

* **搜索面 = 有向量的活跃纸条**（本机 25/47）。没向量的纸条这次**看不见**，不是「没有」。
* **组合池 = 活跃 combo**（本机 593 条）。软删（is_active=False）的一律不出。
* 每次请求**全量载入活跃 combo** 后在内存里按 parent_ids 过滤
  （parent_ids 是 JSON 文本列，SQL 侧无法可移植地过滤）。593 条量级可接受；
  上万条时应改为落库索引或独立向量表 —— **登记为未来的规模上限，不是现在的 bug**。
* **不做 LLM 重排**：候选排序是纯确定性算分（相似度 -> value_score -> 时间 -> id）。
  一旦引入 LLM 重排，就必须先做质量门禁（侦察备忘记录过：本地 LLM 通道可用，
  但**从未用它判过一条**）。
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Sequence

import numpy as np
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.ai.llm import create_llm
from app.config import settings
from app.models.combo import Combo
from app.models.note import Note
from app.models.settings import ScheduleConfig

logger = logging.getLogger("tridea.demand_match")

__all__ = [
    "STATUS_MATCHED",
    "STATUS_LOW_RELEVANCE",
    "STATUS_NO_MATCH",
    "STATUS_UNAVAILABLE",
    "DEFAULT_MIN_SIMILARITY",
    "DEFAULT_STRONG_SIMILARITY",
    "DEFAULT_MAX_PER_NOTE",
    "DEFAULT_LIMIT",
    "NOTE_POOL",
    "TOP_NOTES_SHOWN",
    "NoteHit",
    "unit",
    "rank_notes",
    "decide_status",
    "build_coverage",
    "assemble_candidates",
    "match_demand",
]

# ── 状态（四值互斥；见模块 docstring 边界 ②）─────────────────────────────────
STATUS_MATCHED = "matched"
STATUS_LOW_RELEVANCE = "low_relevance"
STATUS_NO_MATCH = "no_match"
STATUS_UNAVAILABLE = "unavailable"

# ── 默认参数（标定依据见模块 docstring，不是拍的）──────────────────────────────
DEFAULT_MIN_SIMILARITY = 0.55
DEFAULT_STRONG_SIMILARITY = 0.65
DEFAULT_MAX_PER_NOTE = 3
DEFAULT_LIMIT = 5

#: 最多把多少张命中纸条送去组装候选（按相似度降序）。
#: 必须有上界：本机中位每个纸条对应 35 条 combo、最高 71 条 —— 不设界会让一次请求
#: 载入过多候选并把响应撑爆；配合 max_per_note 一起约束输出规模。
NOTE_POOL = 20

#: 响应里回显多少张「参与过打分的纸条」（**含未过阈值的**）。
#: 为什么连没过阈值的也要回显：no_match 时读者要能看到「最高才 0.54」，
#: 否则「没找到」与「检索坏了」在观感上无法区分。
TOP_NOTES_SHOWN = 5


# ── 纯判据（不碰 DB、不碰网络 —— 可离线单测）──────────────────────────────────


def unit(vec: Any) -> np.ndarray | None:
    """把向量归一化成单位向量；空 / 畸形 / 零向量 -> None（**fail-soft，不抛错**）。

    与 app/engine/semantic_dedup._unit 同契约。**刻意不 import 那个私有名**：
    跨层 import 私有符号会把本模块和 engine 的内部实现绑死；这里只复制判据，
    fail-soft 行为由测试里「维度不符 / 零向量 => 跳过而不是崩」的用例钉住。
    """
    if not vec:
        return None
    try:
        arr = np.asarray([float(x) for x in vec], dtype=np.float32)
    except (TypeError, ValueError):
        return None
    if arr.ndim != 1 or arr.size == 0:
        return None
    norm = float(np.linalg.norm(arr))
    if norm == 0.0:
        return None
    return arr / norm


@dataclass(frozen=True)
class NoteHit:
    """一张纸条与需求的相似度。"""

    note_id: str
    content: str
    similarity: float

    def as_dict(self) -> dict:
        return {
            "note_id": self.note_id,
            "note_content": self.content,
            "similarity": round(self.similarity, 4),
        }


def rank_notes(
    demand_vec: np.ndarray | None, notes: Sequence[Note]
) -> tuple[list[NoteHit], int, int]:
    """按余弦给纸条排序（**降序**；同分按 note_id 升序 => 结果确定，可复跑）。

    返回 (hits, dim_mismatched, unusable)：

    * dim_mismatched：向量**维度与需求向量不符**的纸条数（换了 embedding 模型后老向量还在库里）；
    * unusable：向量空 / 畸形 / 零向量，无法参与打分的纸条数。

    两种都是**跳过**（不是当作 0 分、更不是崩）：把「不可比」静默降级成「不相关」，
    正是本仓一贯反对的那种糊状态 —— 所以计数要回传给调用方去如实标注。
    """
    hits: list[NoteHit] = []
    dim_mismatched = 0
    unusable = 0
    if demand_vec is None:
        return hits, dim_mismatched, unusable

    dim = int(demand_vec.size)
    for note in notes:
        vec = unit(getattr(note, "embedding", None))
        if vec is None:
            unusable += 1
            continue
        if int(vec.size) != dim:
            dim_mismatched += 1
            continue
        hits.append(
            NoteHit(
                note_id=str(note.id),
                content=note.content or "",
                similarity=float(np.dot(demand_vec, vec)),
            )
        )
    hits.sort(key=lambda h: (-h.similarity, h.note_id))
    return hits, dim_mismatched, unusable


def decide_status(
    *,
    hit_count: int,
    best_similarity: float | None,
    min_similarity: float,
    strong_similarity: float,
) -> tuple[str, str, str]:
    """三态判定 -> (status, reason, message)。

    判据（**顺序即优先级**，先判「有没有命中」，再判「够不够强」）：
      * 没有任何纸条 >= 弱线 => no_match（**没找到**）
      * 有命中、但最高的也 < 强线 => low_relevance（**找到了但相关度低**）
      * 最高的 >= 强线 => matched
    """
    if hit_count <= 0 or best_similarity is None:
        return (
            STATUS_NO_MATCH,
            "below_min_similarity",
            f"没找到：没有纸条达到弱阈值 {min_similarity}（连最低相关度都不够）。"
            "注意搜索面只覆盖**有向量**的纸条，覆盖率见 coverage —— "
            "「没匹配到」不等于「素材库里没有」，没向量的纸条这次看不到。",
        )
    if best_similarity < strong_similarity:
        return (
            STATUS_LOW_RELEVANCE,
            "below_strong_similarity",
            f"找到 {hit_count} 张相关纸条，但最高相似度 {round(best_similarity, 4)} "
            f"低于强阈值 {strong_similarity} => **相关度低**（不是「没找到」）。"
            "素材库里可能没有真正对应的需求。候选**故意不给** —— 把弱相关命中的产物当方案倒出来，"
            "等于说「这几个大概是你想要的」，而它们很可能不是（宁可少说，也不误导）。"
            f"要看它们名下的产物，把 strong_similarity 调到 {round(best_similarity, 4)} 以下重试；"
            "那只是**放宽判据**，不代表那些产物相关。",
        )
    return (
        STATUS_MATCHED,
        "strong_hit",
        f"匹配到 {hit_count} 张相关纸条，最高相似度 {round(best_similarity, 4)} "
        f"（>= 强阈值 {strong_similarity}）。",
    )


def build_coverage(
    *,
    active_notes: int,
    indexed_notes: int,
    active_combos: int,
    combos_reachable: int,
    dim_mismatched: int = 0,
) -> dict:
    """覆盖率块 —— **本模块存在的理由之一**（边界 ①：不许把覆盖不足伪装成没有）。

    口径（逐条可复算）：

    * indexed_notes：is_active=True **且** embedding_status='ready' **且** embedding IS NOT NULL
      —— 与 api/combos.py::trigger_auto_combo、engine/scheduler.py 用的**同一个定义**；
    * active_notes：全部活跃纸条（分母）；
    * combos_reachable：parent_ids 里**直接含**某张 indexed 纸条的活跃 combo 数。
    """
    missing = max(0, active_notes - indexed_notes)
    pct = round(indexed_notes * 100.0 / active_notes, 1) if active_notes else 0.0
    complete = missing == 0 and dim_mismatched == 0
    statement = (
        f"已覆盖 {indexed_notes}/{active_notes} 张活跃纸条（{pct}%）；"
        f"其余 {missing} 张**没有向量**，本次语义匹配看不到它们。"
        "【没匹配到 != 素材库里没有】：未覆盖的纸条必须另行人工/关键词核过才能下结论。"
    )
    if dim_mismatched:
        statement += f"另有 {dim_mismatched} 张纸条的向量维度与本次查询不符，已跳过。"
    return {
        "active_notes": active_notes,
        "indexed_notes": indexed_notes,
        "notes_without_embedding": missing,
        "notes_dim_mismatched": dim_mismatched,
        "ratio": f"{indexed_notes}/{active_notes}",
        "pct": pct,
        "active_combos": active_combos,
        "combos_reachable_from_index": combos_reachable,
        "complete": complete,
        "statement": statement,
    }


def assemble_candidates(
    *,
    hits: Sequence[NoteHit],
    combos_by_note: dict[str, list[Combo]],
    limit: int,
    max_per_note: int,
    note_pool: int = NOTE_POOL,
) -> tuple[list[dict], int]:
    """把命中纸条 + 它们的 combo 组装成候选（纯函数）。

    候选口径：**只在 parent_ids 里直接含命中纸条的活跃 combo 中选** ——
    素材库没被绕过，来源关系一句话讲得清（见模块 docstring）。

    排序键（全确定性，可复跑）：相似度降序 -> value_score 降序 -> created_at 降序 -> combo_id 升序。
    排序主键取该 combo 命中的纸条里**最高的那个相似度**。

    max_per_note：**同一张纸条最多贡献几条候选**。
    为什么需要：本机中位每纸条 35 条 combo => 不设限时一次请求会把「同一张纸条的 5 个近义产物」
    全倒出来（正是侦察报告点名的「同一批纸条产出 4 个近义名」那个病）。
    被这条上限挡掉的候选**计入返回值第二个元素**，由调用方回显（不静默吞掉）。
    """
    if limit <= 0:
        return [], 0

    grouped: dict[str, dict] = {}
    for hit in list(hits)[:note_pool]:
        for combo in combos_by_note.get(hit.note_id, []):
            cid = str(combo.id)
            slot = grouped.setdefault(
                cid,
                {
                    "combo_id": cid,
                    "combo_content": combo.content or "",
                    "combo_content_en": combo.content_en or "",
                    "combo_type": combo.combo_type,
                    "category": combo.category,
                    "combo_level": combo.combo_level,
                    "value_score": combo.value_score,
                    "practicality_score": combo.practicality_score,
                    "parent_ids": [str(p) for p in (combo.parent_ids or [])],
                    "created_at": combo.created_at,
                    "matched_notes": [],
                    "_best": None,
                },
            )
            slot["matched_notes"].append(hit)
            if slot["_best"] is None or hit.similarity > slot["_best"].similarity:
                slot["_best"] = hit

    rows = list(grouped.values())
    rows.sort(
        key=lambda r: (
            -float(r["_best"].similarity),
            -float(r["value_score"] or 0.0),
            -(r["created_at"] or datetime.min).timestamp(),
            r["combo_id"],
        )
    )

    out: list[dict] = []
    per_note: dict[str, int] = {}
    dropped = 0
    for row in rows:
        if len(out) >= limit:
            break
        primary = row["_best"].note_id
        if per_note.get(primary, 0) >= max_per_note:
            dropped += 1
            continue
        per_note[primary] = per_note.get(primary, 0) + 1
        best = row.pop("_best")
        row["matched_notes"] = [
            h.as_dict()
            for h in sorted(row["matched_notes"], key=lambda h: (-h.similarity, h.note_id))
        ]
        row["best_similarity"] = round(best.similarity, 4)
        row["best_note_id"] = best.note_id
        # 引用通道 + 来源自述：候选**不是 LLM 生成的**，是这条纸条直接产出的 combo
        row["evidence"] = [f"combo:{row['combo_id']}"] + [
            f"note:{h['note_id']}" for h in row["matched_notes"]
        ]
        row["origin"] = "combo.parent_ids 直接包含命中纸条（combos.content 原文，未经 LLM 改写）"
        row["created_at"] = row["created_at"].isoformat() if row["created_at"] else None
        out.append(row)
    return out, dropped


# ── 编排（DB + 一次 embed 调用）───────────────────────────────────────────────


def _iso(dt: datetime | None) -> str | None:
    return dt.isoformat() if dt else None


async def _resolve_embed_config(db: AsyncSession) -> tuple[str, str, str]:
    """embed provider 的解析顺序：schedule_config 优先，回落全局 settings。

    与纸条向量**产出的那条链**（services/derived_jobs.py::handle_note_embedding，
    配置来自 ScheduleConfig）保持同源 —— 否则「查询用的模型」和「入库向量的模型」
    可能不是同一个，余弦就不可比了（那是比「相关度低」更坏的一种错：**看起来能跑**）。
    """
    config = await db.scalar(select(ScheduleConfig).limit(1))
    base = ((config.embed_base_url if config else "") or "") or settings.OPENAI_BASE_URL
    key = ((config.embed_api_key if config else "") or "") or (settings.OPENAI_API_KEY or "")
    model = ((config.embed_model if config else "") or "") or settings.EMBEDDING_MODEL
    return base or "", key or "", model or ""


def _criterion() -> dict:
    """口径自述（响应自带判据，读者不必去猜实现 —— 与 /api/tasks/stats 同风格）。"""
    return {
        "indexed_note_definition": (
            "笔记向量索引 = notes.is_active=1 AND notes.embedding_status='ready' "
            "AND notes.embedding IS NOT NULL（与 api/combos.py::trigger_auto_combo 同一口径）"
        ),
        "candidate_definition": (
            "候选 = 活跃 combo，其 parent_ids **直接包含**某张命中纸条；"
            "不递归展开 combo 链（来源关系必须一句话讲得清）"
        ),
        "ranking": "best_similarity desc -> value_score desc -> created_at desc -> combo_id asc",
        "status_semantics": {
            "matched": "有纸条 >= strong_similarity => 真匹配",
            "low_relevance": "有纸条 >= min_similarity 但全部 < strong_similarity => 相关度低",
            "no_match": "没有纸条 >= min_similarity => 没找到",
            "unavailable": "检索**没跑成**（无 provider / 调用失败 / 索引为空 / 维度不符）"
                           "—— 与「没找到」是两件事，不得互替",
        },
        "no_llm_generation": True,
        "candidate_content_source": "combos.content 原文（可用 GET /api/combos/{combo_id} 回读核对）",
    }


def _unavailable(
    *,
    demand: str,
    reason: str,
    message: str,
    coverage: dict,
    thresholds: dict,
    embed_calls: int = 0,
) -> dict:
    """**检索没跑成**的统一出口（unavailable）。

    刻意与 no_match 分开：provider 挂了 / 没配 / 维度不符，都**不是**「素材库里没有」。
    把它们糊成「没找到」会让读者得出完全错误的结论（而且看不出来）。
    """
    return {
        "demand": demand,
        "status": STATUS_UNAVAILABLE,
        "reason": reason,
        "message": message,
        "candidates": [],
        "candidate_count": 0,
        "dropped_by_per_note_cap": 0,
        "hit_count": 0,
        "best_similarity": None,
        "notes_considered": [],
        "thresholds": thresholds,
        "coverage": coverage,
        "criterion": _criterion(),
        "budget": {"embed_calls": embed_calls, "chat_calls": 0},
    }


async def match_demand(
    db: AsyncSession,
    demand: str,
    *,
    limit: int = DEFAULT_LIMIT,
    min_similarity: float = DEFAULT_MIN_SIMILARITY,
    strong_similarity: float = DEFAULT_STRONG_SIMILARITY,
    max_per_note: int = DEFAULT_MAX_PER_NOTE,
    privileged: bool = False,
) -> dict:
    """从素材库按**语义**匹配一句需求 -> 候选方案（本卡的唯一入口）。

    只发 **1 次** embed 调用、**0 次** chat 调用（响应 budget 里是机械事实）。

    ⚠️ `privileged`（敏感隔离阶段 2）：本端点虽然是 POST（路由原因，见 api/combos.py），
    但语义是**纯检索读** —— 候选来自 notes 向量 + combo 原文，必须与 `/api/notes`、
    `/api/combos` 同一收窄（否则它就是绕过两个列表过滤的旁路）。默认 False = 安全侧。
    """
    from app.sensitivity import visible_child_clause, visible_combo_clause

    demand = (demand or "").strip()
    thresholds = {
        "min_similarity": min_similarity,
        "strong_similarity": strong_similarity,
        "max_per_note": max_per_note,
        "limit": limit,
        "note_pool": NOTE_POOL,
    }

    active_notes = int(
        await db.scalar(
            select(func.count()).select_from(Note)
            .where(Note.is_active == True)  # noqa: E712
            .where(visible_child_clause(Note, privileged=privileged))
        )
        or 0
    )
    indexed_rows = (
        (
            await db.execute(
                select(Note).where(
                    Note.is_active == True,  # noqa: E712
                    Note.embedding_status == "ready",
                    Note.embedding.isnot(None),
                    visible_child_clause(Note, privileged=privileged),
                )
            )
        )
        .scalars()
        .all()
    )
    indexed_notes = len(indexed_rows)

    combo_rows = (
        (await db.execute(
            select(Combo)
            .where(Combo.is_active == True)  # noqa: E712
            .where(visible_combo_clause(privileged=privileged))
        ))
        .scalars()
        .all()
    )
    indexed_ids = {str(n.id) for n in indexed_rows}
    combos_by_note: dict[str, list[Combo]] = {nid: [] for nid in indexed_ids}
    combos_reachable = 0
    for combo in combo_rows:
        parents = {str(p) for p in (combo.parent_ids or [])}
        touched = parents & indexed_ids
        if touched:
            combos_reachable += 1
            for nid in touched:
                combos_by_note[nid].append(combo)

    coverage = build_coverage(
        active_notes=active_notes,
        indexed_notes=indexed_notes,
        active_combos=len(combo_rows),
        combos_reachable=combos_reachable,
    )

    if indexed_notes == 0:
        return _unavailable(
            demand=demand,
            reason="empty_index",
            message=(
                "检索没跑成：库里没有**任何**带向量的活跃纸条（索引为空），"
                "本次不是「没找到」，而是**根本没东西可搜**。"
            ),
            coverage=coverage,
            thresholds=thresholds,
        )

    base_url, api_key, model = await _resolve_embed_config(db)
    if not api_key:
        return _unavailable(
            demand=demand,
            reason="no_embed_provider",
            message=(
                "检索没跑成：未配置 embedding provider（embed_api_key 为空），"
                "无法把需求编码成向量。**这不是「没找到」** —— "
                "配置好 provider 后同一句需求可能立刻就有结果。"
            ),
            coverage=coverage,
            thresholds=thresholds,
        )

    try:
        llm = create_llm(embed_base_url=base_url, embed_api_key=api_key, embed_model=model)
        raw_vec = await llm.embed(demand)
    except Exception as exc:  # noqa: BLE001 —— 检索失败必须是 unavailable，绝不静默变 no_match
        logger.warning("demand embedding failed: %s: %s", type(exc).__name__, exc)
        return _unavailable(
            demand=demand,
            reason="embed_failed",
            message=(
                f"检索没跑成：embedding 调用失败（{type(exc).__name__}）。"
                "**这不是「没找到」** —— 是检索这一环没完成，可稍后重试。"
            ),
            coverage=coverage,
            thresholds=thresholds,
            embed_calls=1,
        )

    demand_vec = unit(raw_vec)
    if demand_vec is None:
        return _unavailable(
            demand=demand,
            reason="embed_empty",
            message=(
                "检索没跑成：embedding provider 返回了空/零向量，无法参与相似度计算。"
                "**这不是「没找到」**。"
            ),
            coverage=coverage,
            thresholds=thresholds,
            embed_calls=1,
        )

    hits, dim_mismatched, _unusable = rank_notes(demand_vec, list(indexed_rows))
    if dim_mismatched:
        coverage = build_coverage(
            active_notes=active_notes,
            indexed_notes=indexed_notes,
            active_combos=len(combo_rows),
            combos_reachable=combos_reachable,
            dim_mismatched=dim_mismatched,
        )
    if not hits and dim_mismatched:
        # **全部**索引向量都与查询向量维度不符 => 检索实际没跑成（换了 embedding 模型）
        return _unavailable(
            demand=demand,
            reason="dim_mismatch",
            message=(
                f"检索没跑成：{dim_mismatched} 张索引纸条的向量维度与本次查询不符"
                "（通常是换了 embedding 模型但老向量还在库里）。"
                "**这不是「没找到」** —— 是索引与查询不可比，需要重算纸条向量。"
            ),
            coverage=coverage,
            thresholds=thresholds,
            embed_calls=1,
        )

    qualified = [h for h in hits if h.similarity >= min_similarity]
    best = qualified[0].similarity if qualified else (hits[0].similarity if hits else None)
    status, reason, message = decide_status(
        hit_count=len(qualified),
        best_similarity=best if qualified else None,
        min_similarity=min_similarity,
        strong_similarity=strong_similarity,
    )

    # ── 候选**只在真匹配时**给 ────────────────────────────────────────────────
    # low_relevance 刻意**不给候选**（这是一条判据，不是省事）：
    #   弱相关命中的纸条往往与需求并不相干（实测：「我想做个能自动整理会议纪要的工具」
    #   最高只到 0.636，榜首是「我想做一个用AI生成音乐的工具」）。把这类纸条的 combo
    #   当候选倒出来，等于**把弱相关伪装成匹配** —— 与卡上「不许把覆盖不足伪装成没有」
    #   是同一个病的两面。信息并没有被毁掉：最接近的纸条与相似度仍在 notes_considered 里，
    #   人可自行判断；调用方若确实想看，显式把 strong_similarity 调低即可（knob 是明摆的）。
    candidates: list[dict] = []
    dropped = 0
    if status == STATUS_MATCHED and qualified:
        candidates, dropped = assemble_candidates(
            hits=qualified,
            combos_by_note=combos_by_note,
            limit=limit,
            max_per_note=max_per_note,
        )
        message += (
            f"给出 {len(candidates)} 条候选方案。"
            if candidates
            else "但索引里这些纸条**没有任何活跃 combo 直接由它们产出** => 无候选可给"
                 "（不是没匹配到纸条）。"
        )

    return {
        "demand": demand,
        "status": status,
        "reason": reason,
        "message": message,
        "candidates": candidates,
        "candidate_count": len(candidates),
        "dropped_by_per_note_cap": dropped,
        "hit_count": len(qualified),
        "best_similarity": round(best, 4) if best is not None else None,
        "notes_considered": [h.as_dict() for h in hits[:TOP_NOTES_SHOWN]],
        "thresholds": thresholds,
        "coverage": coverage,
        "criterion": _criterion(),
        "budget": {"embed_calls": 1, "chat_calls": 0},
        "combo_pool_scan": {"active_combos_scanned": len(combo_rows)},
        "generated_at": _iso(datetime.utcnow()),
    }
