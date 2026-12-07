"""auto_combo 的语义去重闸（task-8 B）—— **纯判据，不写库、不加列、不迁移**。

## 为什么需要它

字面闸（auto_combiner._char_ngram_jaccard，字符 3-gram Jaccard，阈值 0.85）在生产上
**拦截力为 0**：568 条 active 两两算，>0.85 的 **0 对**、>0.5 的 1 对（live-now.db 实测）。
根因不是阈值调错了，而是**比错了东西** —— LLM 每次换个说法，字面相似度天然极低。

真症状是**同质**，实测（同一次 job 产出的一组）：
    构建「原子化CI哨兵」/「AtomicGuard」/「AtomNote Agent」/
    「原子契约编译器」/「AtomOps CLI」           ← 5 条其实是同一个念头
    且 25 个 note 撑起 568 条 combo（中位每 note 33 条、最高 66 条）

## 判据（刻意不是「文本像不像」，也不是「id 像不像」）

先把每个 parent **递归展开成「它最终由哪些 note 组成」**（combo → 它的 parents → note），
两个组合的「重叠」以 **note 集合** 论，而不是以直接 id 论。这一步是实测修出来的：

    候选 [noteA, Combo1]，其中 Combo1 = [noteX, noteY]
    ⇒ 直接 id 交集为空，但它和 [noteX, Combo1] 显然在讲同一批素材

（未展开时实测漏拦：run1 产出 C1，run2 立刻走 [source2, C1] 组合绕过闸。）

展开之后，拦一条**即将落库**的 combo，当且仅当**已有活 combo 与它共享至少一个 note**，
且**两条与闸同时成立**：

    ① 整组素材质心相似：cos(new_centroid, old_centroid) >= 0.97
       ——「这次合出来的题目跟上次是同一件事」
    ② 非共享 note 之间相似：两侧「各自独有的 note」之间的**最小**余弦 >= 0.97
       ——「换掉的那个素材也是等价的」

两条缺一不可：只看 ② 会误伤（见下），只看 ① 会把「同主题但换了素材」的全杀掉。
两侧任一为空（note 集合完全相同或完全包含）= 归精确去重管，本判据**不越界**。

## 数值依据（不是拍的）

live-now.db 全量 596 条 retro 模拟 + **5774 对「共享 note」的对照实验**：

* 只按 ② 拦：需 >=0.90 才有效，而 0.90 档下被拦的 14 对里混着
  「截图工具 vs 密钥管理」这种毫不相干的组合 —— **误伤**。
* 加 ① 之后，0.97 档**零误伤**：5774 对里质心 >=0.97 的共 15 对，
  ② 的余弦**最低 0.653**（中位 0.902）⇒ 没有一对是「真不同的第二父」。
* 反向对照：**76 对**余弦 <0.45 的 note 组合，在 ① 成立的前提下**被 ② 全部放行（0 误拦）**。

=> 选 0.97 = 「宁可漏拦，不可误伤真产出」（老板硬约束：不许为了降量而误伤）。

## 为什么不需要给 combos 加 embedding 列

质心是**从 parent 现算**的：note 有 embedding（生产 25/70 ready），combo 的 parent 可以
递归落到 note。实测 **596/596 条 combo 的质心都能算出来**（递归 <=3 层）。
所以本判据对 combos 表**零 schema 依赖**。

## ⚠️ 展开：必须精确，且查表必须含非活 combo（卡 a0f38f36，2026-09-28 用真实数据定）

早期版本的两条**静默截断**合起来制造了**假阳性**（不是漏拦）——这是本卡查出来的真因：

1. `combo_note_ids` / `combo_centroid` 的递归以 **max_depth=3** 防环，超出即 `continue`；
2. 调用方 `_load_semantic_context` 的 `combos_by_id` 只装**活** combo，
   而活 combo 的 parent 可能是**已被软删**的旧 combo ⇒ 递归查不到，同样 `continue`。

两处都**不报错、不打日志、不计数**。后果是展开集合**悄悄变小**：两条素材完全不同的
combo 会塌陷成同一个残缺集合，于是命中那条**无阈值门**的 `same_note_set` 快速路径。

live 库实测（593 条活 combo，2026-09-28 快照，`_audit/combo-dedup/` 全套 probe 可复跑）：

| 口径 | 有损展开条数 | same_note_set 命中对 | 其中素材其实不同（误伤） |
|---|---|---|---|
| 现状：活 combo 查表 + depth<=3 | 101/593 | 204 | **35** |
| 仅换全量查表（含非活） | 85 | 204 | 9 |
| 全量查表 + 穷尽展开（本版） | **0** | 106 | **0** |

防环改用 **seen 集合（路径去重）**：无环图 ⇒ 穷尽展开、集合精确；
有环的脏数据 ⇒ seen 剪枝，**仍然终止**（等价于旧版的安全性，但不再静默丢素材）。
`max_depth` 保留为**可选的硬保险**（默认 None=不设限），一旦启用就会降低精度。

⚠️ **闸②（diversity）在 live 数据上是死闸，不要指望它**：
它的判据是「两个**不同** note 之间的余弦 >= 0.97」。实测在 957 对「闸① 已通过」的对上，
闸② 取值 **max=0.9015、中位 0.6073** ⇒ 0.97 恒够不着，**实际拦截力恰为 0**。
真正在拦东西的只有 `same_note_set` 分支。故本卡**不动闸② 的判据结构**（那属另一张卡的
范围），只把它的**输入**修准：展开精确之后，same_note_set 的误伤自然归零。

## ★ 卡 9aeaffbf（2026-10-08）：**结案 —— 闸② 定性为「防御性闸」，不期待它触发**

### 为什么不是「阈值定高了」，是**判据量纲不对**
复跑 `probe12_structural.py`（生产快照，2026-10-08）：
```
两两 note 余弦（29 个有向量的 note，406 对）: max=1.0000  p99=0.9950  中位=0.5197
闸② 在「闸① 已通过」的 885 对上           : max=0.9015  p99=0.9015  中位=0.6032
```
⇒ **两两 note 能到 1.0，但闸② 在真实配对上界只有 0.9015**。

**机制**：能通过闸①（质心余弦 ≥0.97）的两组素材，其独有 note 在向量空间里
**被质心重叠性拉平了** ⇒ **结构上不可能**出现「独有 note 之间 ≥0.97」。
即闸② 的**触发条件自相矛盾**：要过闸① 就必须高度重合，高度重合就不可能有高差异度的独有 note。

### 为什么**不改**它（三条，都基于数据）
1. **调阈值是纯亏**（报告 §4c 实测）：0.97→0.90 只换来 **+7 拦截 / 7 条误伤**（1:1 无净收益）；
   0.97→0.95 **完全无效**（够不到）。
2. **换判据 = 改去重强度**：当前 0 误伤是**已被数据验证**的；换未验证的判据，
   风险全在「误伤真产出」一侧 —— 与老板硬约束（**宁可漏拦，不可误伤**）相反。
3. **实际拦截力已足够**：存量 94~109 条重复**全部**由 `same_note_set`（无阈值门）拦下。

### 闸② 的**存在价值**（别删它）
它是**防御**：万一将来出现「素材几乎完全重合、但有独有 note」的极端对，它是最后一道。
⇒ **保留，但明确写下「它不会在日常数据上触发」** —— 免得读者误以为「重复没被拦住 = 闸② 失灵」。
"""

from __future__ import annotations

from typing import Iterable, Sequence

import numpy as np

from app.config import settings
from app.models.combo import Combo
from app.models.note import Note

__all__ = [
    "NoteSimilarity",
    "build_note_similarity",
    "combo_note_ids",
    "combo_centroid",
    "find_semantic_duplicate",
    "over_note_limit",
    "over_round_limit",
    "over_day_limit",
]


def _unit(vec) -> np.ndarray | None:
    """把 embedding 归一化成单位向量；空/畸形/零向量 → None（**不抛错**，fail-soft）。"""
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


class NoteSimilarity:
    """note 向量快照：**单位化过**，cosine() 就是点积（避免每次重算范数）。

    刻意做成「一次性快照 + 纯查询」：调用方在事务里取一次 note 列表，之后判据里**不再碰 DB**，
    这样闸是纯函数、可单测、也不会因为懒加载触发额外 IO。
    """

    __slots__ = ("_vectors",)

    def __init__(self, vectors: dict[str, np.ndarray]):
        self._vectors = vectors

    @classmethod
    def from_notes(cls, notes: Iterable[Note]) -> "NoteSimilarity":
        vectors: dict[str, np.ndarray] = {}
        for note in notes:
            unit = _unit(getattr(note, "embedding", None))
            if unit is not None:
                vectors[str(note.id)] = unit
        return cls(vectors)

    def get(self, note_id) -> np.ndarray | None:
        return self._vectors.get(str(note_id))

    def __len__(self) -> int:
        return len(self._vectors)

    def cosine(self, a, b) -> float | None:
        va, vb = self.get(a), self.get(b)
        if va is None or vb is None or va.size != vb.size:
            return None
        return float(np.dot(va, vb))


def build_note_similarity(notes: Iterable[Note]) -> NoteSimilarity:
    """NoteSimilarity.from_notes 的函数式别名（调用点更好读）。"""
    return NoteSimilarity.from_notes(notes)


# ── 展开：**必须精确**（卡 a0f38f36）────────────────────────────────────────
#
# ⚠️ 历史坑（用真实数据查出来的，别再改回去）：早期版本用 `max_depth=3` 当防环手段，
# 每一次「超深」或「查不到」都**静默 continue**（无日志、无计数），于是展开集合会
# **悄悄变小**。后果不是「少拦」，而是**假阳性**：两条素材完全不同的 combo 会被
# 塌陷成同一个残缺集合，命中的是那条**无阈值门**的 same_note_set 快速路径。
#
# live 库实测（593 条活 combo，2026-09-28 快照）：
#   · 直接 parent 里 **18 个指向非活 combo**（被软删的旧产物仍在被引用）；
#   · 现状展开有损的 **101/593 条**，共丢掉 **211 个素材引用**；
#   · same_note_set 命中 204 对，其中 **35 对素材其实不同**（= 误伤）；
#   · 若把查表换成「全部 combo」再叠加穷尽展开 ⇒ 有损 **0** 条、素材误伤 **0** 对。
#
# 所以本函数的防环手段是 **seen 集合（路径去重）**，不是深度上限：
#   · 无环图（生产实际形态）⇒ 穷尽展开，集合**精确**；
#   · 有环的脏数据 ⇒ seen 命中即剪枝，**仍会终止**（等价于旧版的行为，但不再静默丢素材）。
# `max_depth` 保留为**可选**的硬保险（默认 None = 不设限），仅给「极端深链 + 性能」
# 场景兜底；它一旦被触发就**降低精度**，调用方应知道自己在做什么。


def combo_note_ids(
    parent_ids: Sequence[str],
    *,
    note_sim: NoteSimilarity,
    combos_by_id: dict[str, Combo],
    depth: int = 0,
    max_depth: int | None = None,
    _seen: frozenset[str] = frozenset(),
) -> set[str]:
    """一组 parent 最终由**哪些 note** 组成（递归展开 combo）。

    这是判据的「重叠」口径：以 note 集合论，而不是直接 id 交集。
    展开不出任何 note（脏数据 / 纯 combo 链）⇒ 空集 ⇒ 调用方会把它当「不可判」而放行。

    ⚠️ **调用方必须把「全部 combo」传进 combos_by_id**（不只是活着的那些）：
    活 combo 的 parent 可能是**已被软删**的 combo，只查活集合会让展开截断、
    把不同的素材塌陷成同一个残缺集合 ⇒ same_note_set 分支误伤（实测 35 对）。
    详见本文件顶部「展开：必须精确」一节。
    """
    found: set[str] = set()
    for pid in parent_ids or []:
        key = str(pid)
        if note_sim.get(key) is not None:
            found.add(key)
            continue
        if max_depth is not None and depth >= max_depth:
            continue
        if key in _seen:
            continue
        parent = combos_by_id.get(key)
        if parent is None:
            continue
        found |= combo_note_ids(
            parent.parent_ids or [],
            note_sim=note_sim,
            combos_by_id=combos_by_id,
            depth=depth + 1,
            max_depth=max_depth,
            _seen=_seen | {key},
        )
    return found


def combo_centroid(
    parent_ids: Sequence[str],
    *,
    note_sim: NoteSimilarity,
    combos_by_id: dict[str, Combo],
    depth: int = 0,
    max_depth: int | None = None,
    _seen: frozenset[str] = frozenset(),
) -> np.ndarray | None:
    """把一组 parent 折成**单位质心**；算不出（无任何可用向量）→ None。

    * note parent → 直接用它的向量；
    * combo parent → 递归取那个 combo 的质心（**seen 集合防环**，不是深度上限）；
    * 一条向量都拿不到 → None（**不猜、不兜底**：宁可不判，也不拿半截数据去拦）。

    ⚠️ 与 combo_note_ids 同一条纪律：**combos_by_id 要传全部 combo**（含非活）。
    只传活 combo 时，被软删的 parent 会让递归**静默截断** ⇒ 质心基于残缺素材算出，
    既可能误判、也可能漏判（实测 18 个活 combo 的直接 parent 指向非活 combo）。
    """
    vectors: list[np.ndarray] = []
    for pid in parent_ids or []:
        unit = note_sim.get(pid)
        if unit is not None:
            vectors.append(unit)
            continue
        if max_depth is not None and depth >= max_depth:
            continue
        key = str(pid)
        if key in _seen:
            continue
        parent = combos_by_id.get(key)
        if parent is None:
            continue
        sub = combo_centroid(
            parent.parent_ids or [],
            note_sim=note_sim,
            combos_by_id=combos_by_id,
            depth=depth + 1,
            max_depth=max_depth,
            _seen=_seen | {key},
        )
        if sub is not None:
            vectors.append(sub)
    if not vectors:
        return None
    mean = np.mean(np.asarray(vectors, dtype=np.float32), axis=0)
    norm = float(np.linalg.norm(mean))
    if norm == 0.0:
        return None
    return mean / norm

def _find_overlapping(
    new_notes: set[str],
    *,
    old: Combo,
    note_sim: NoteSimilarity,
    combos_by_id: dict[str, Combo],
) -> tuple[list[str], list[str], list[str]] | None:
    """两组的 note 重叠情况 → (only_new, only_old, shared)；无重叠 → None。

    **包含也算重叠**（一侧为空是合法形态，由调用方按方向处理）：实测主路径正是
    「候选 ⊇ 既有」——run1 产出 C1=[共享, 等价]，run2 立刻走 [另一个等价, C1]，
    其 only_old 为空。早期版本在这里直接 return None，导致主路径整条绕过闸。
    """
    old_notes = combo_note_ids(old.parent_ids or [], note_sim=note_sim, combos_by_id=combos_by_id)
    shared = new_notes & old_notes
    if not shared:
        return None
    return sorted(new_notes - old_notes), sorted(old_notes - new_notes), sorted(shared)


def find_semantic_duplicate(
    new_parent_ids: Sequence[str],
    *,
    new_centroid: np.ndarray | None,
    new_note_ids: set[str] | None = None,
    siblings: Iterable[Combo],
    note_sim: NoteSimilarity,
    combos_by_id: dict[str, Combo],
    centroid_threshold: float | None = None,
    diversity_threshold: float | None = None,
) -> tuple[dict | None, Combo | None]:
    """判「这次融合是不是重复劳动」。命中 → (证据 dict, 重复到的那条 combo)；否则 (None, None)。

    siblings = **与本次候选共享至少一个 note 的既有活 combo**。调用方筛好传进来，
    本函数不查库（纯函数，可离线单测）。new_note_ids 省略时按 new_parent_ids 现算。
    """
    if new_centroid is None:
        return None, None
    ct = (
        centroid_threshold
        if centroid_threshold is not None
        else settings.AUTO_COMBO_SEMANTIC_DEDUP_THRESHOLD
    )
    dt = (
        diversity_threshold
        if diversity_threshold is not None
        else settings.AUTO_COMBO_DIVERSITY_THRESHOLD
    )
    if new_note_ids is None:
        new_note_ids = combo_note_ids(
            new_parent_ids, note_sim=note_sim, combos_by_id=combos_by_id
        )
    for old in siblings:
        overlap = _find_overlapping(
            new_note_ids, old=old, note_sim=note_sim, combos_by_id=combos_by_id
        )
        if overlap is None:
            continue
        only_new, only_old, shared = overlap
        old_centroid = combo_centroid(
            old.parent_ids or [], note_sim=note_sim, combos_by_id=combos_by_id
        )
        if old_centroid is None or old_centroid.size != new_centroid.size:
            continue
        centroid_cos = float(np.dot(new_centroid, old_centroid))
        if centroid_cos < ct:
            continue
        # 闸 ②：**「多出来的那一侧」的每个 note，都要能在对面找到等价物**。
        # 两个方向分别处理（实测主路径是「候选 ⊇ 既有」，只有一个方向能覆盖它）：
        #   · only_new 非空：候选带来的新素材，每一个都必须与「既有独有 note」之一等价
        #     —— 即「换了个说法重讲同一件事」；
        #   · only_old 非空：既有比候选多出来的那些，每一个也必须能在候选侧找到等价物
        #     —— 即「候选是既有的删减版，没带来新增量」；
        #   · 两侧都空：**note 集合完全相同**（素材一个字没变）⇒ 见下方单独分支。
        if not only_new and not only_old:
            # 直接 parent 集合也完全相同 ⇒ 归既有「精确 pair 去重」管，本判据**不越界**（放行）。
            new_direct = {str(x) for x in (new_parent_ids or [])}
            old_direct = {str(x) for x in (old.parent_ids or [])}
            if new_direct == old_direct:
                continue
            # ⚠️ **相同 note 集合但不同直接 parent** = 同一批素材换了个包装再产一次。
            # 实测主路径：C1=[共享,等价] 已入库后，下一轮立刻走 **merge 路径** [共享, C1]
            # （C1 本身就含共享）—— 展开后 note 集合与 C1 完全相同，一个字的新素材都没有，
            # 却照样烧掉一次 LLM 调用。这类不该放行。
            # 不设阈值门：note 集合相同意味着「零新增素材」，任何阈值都拦不住它，
            # 而放行它的唯一后果就是重复产出（正是本卡要治的病）。
            return (
                {
                    "reason": "semantic_duplicate",
                    "duplicate_of": str(old.id),
                    "duplicate_of_created_at": old.created_at.isoformat() if old.created_at else None,
                    "centroid_cosine": round(centroid_cos, 4),
                    "other_parent_cosine": None,
                    "centroid_threshold": ct,
                    "diversity_threshold": dt,
                    "same_note_set": True,
                    "new_note_ids": sorted(new_note_ids),
                    "duplicate_note_ids": sorted(shared),
                },
                old,
            )
        other_min: float | None = None
        for extra, base in ((only_new, only_old or shared), (only_old, only_new or shared)):
            for a in extra:
                va = note_sim.get(a)
                if va is None:
                    continue
                best: float | None = None
                for b in base:
                    vb = note_sim.get(b)
                    if vb is None or vb.size != va.size:
                        continue
                    dot = float(np.dot(va, vb))
                    best = dot if best is None else max(best, dot)
                if best is None:
                    continue
                other_min = best if other_min is None else min(other_min, best)
        if other_min is None or other_min < dt:
            continue
        return (
            {
                "reason": "semantic_duplicate",
                "duplicate_of": str(old.id),
                "duplicate_of_created_at": old.created_at.isoformat() if old.created_at else None,
                "centroid_cosine": round(centroid_cos, 4),
                "other_parent_cosine": round(other_min, 4),
                "centroid_threshold": ct,
                "diversity_threshold": dt,
                "new_note_ids": sorted(new_note_ids),
                "duplicate_note_ids": sorted(
                    combo_note_ids(old.parent_ids or [], note_sim=note_sim, combos_by_id=combos_by_id)
                ),
            },
            old,
        )
    return None, None


# ── 配额闸（纯函数，同上：判据与调用点分离，便于单测与复用）────────────────────


def over_note_limit(
    counts_per_note: dict[str, int], parent_ids: Sequence[str], limit: int | None = None
) -> str | None:
    """返回**第一个**已达上限的 note id（无则 None）。

    只看 note parent：combo parent 不参与 per-note 限流（与既有 _under_limit 口径一致，
    见 auto_combiner 里那条注释 —— 计数 dict 的语义是「每个 Note 被融合了多少次」）。
    """
    cap = limit if limit is not None else settings.AUTO_COMBO_MAX_PER_NOTE
    for pid in parent_ids or []:
        if counts_per_note.get(str(pid), 0) >= cap:
            return str(pid)
    return None


def over_round_limit(created_count: int, limit: int | None = None) -> bool:
    """本轮已产出数是否已达上限。"""
    cap = limit if limit is not None else settings.AUTO_COMBO_MAX_PER_ROUND
    return created_count >= cap


def over_day_limit(today_count: int, limit: int | None = None) -> bool:
    """今天（UTC 日）已产出数是否已达上限 —— 跨轮次的闸，防「每 4h 一轮、无人读也照跑」。"""
    cap = limit if limit is not None else settings.AUTO_COMBO_MAX_PER_DAY
    return today_count >= cap
