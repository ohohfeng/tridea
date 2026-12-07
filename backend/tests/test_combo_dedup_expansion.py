# -*- coding: utf-8 -*-
"""卡 a0f38f36：combo 重复产出治理 —— **展开精确性**的机械守卫。

## 查出来的两件事（真实数据，可复跑；probe 脚本在 X:/Workspace/_audit/combo-dedup/）

① **那四条不是「0.97 没拦住」，而是当时闸还没上线。**
   四条（KeyVault Sync / KeyFlow 密钥流 / API Key Flow / KeyFlow 聚合中枢）同属
   job 54ccc5c1，诞生于 2026-09-27 12:51（本地）；语义去重的提交 9ef6c55 在 **13:51**。
   三条独立硬闸，任一成立即「新版当时没在跑」（而该 job 实际产出 5 条）：
     · 人口闸 MAX_POPULATION=300，job 开始时活 combo=**588** ⇒ 新版会当场 break（产 0）
     · per-note 闸 MAX_PER_NOTE=8，source note 已被 **66** 条引用 ⇒ 新版会拦（产 0）
     · 每日闸 20，当日已产 5 ⇒ 不构成矛盾
   反向对照：20:51 的 job 8d900367 活 combo=593（>=300）⇒ 预期 0、实际 0（与新版本自洽）。

② **本卡真正要修的不是阈值，是「展开静默截断」—— 而且 bug 在调用方，不在纯函数。**
   旧版 _load_semantic_context 的查表只装**活** combo（where is_active == True），
   而活 combo 的 parent 可能是**已被软删**的旧 combo ⇒ 递归 combos_by_id.get() 拿到 None
   ⇒ **静默 continue**（不打日志、不计数）⇒ 展开集合悄悄变小
   ⇒ 两条素材**完全不同**的 combo 塌陷成同一个残缺集合
   ⇒ 命中那条**无阈值门**的 same_note_set 快速路径 ⇒ **假阳性（误伤）**。
   live 库实测：有损展开 101/593；same_note_set 命中 204 对，其中 **35 对素材其实不同**。
   换成「全量查表（含非活）+ 穷尽展开（seen 防环取代 max_depth=3）」后：有损 0、误伤 0。

另一条同等重要的负向结论（本卡**不改**，但要有守卫防后人误判）：
**闸2（diversity）在 live 数据上是死闸** —— 它判的是「两个**不同** note 的余弦」，
在 957 对「闸1 已通过」的对上实测 max=**0.9015** < 阈值 0.97 ⇒ 拦截力恒为 **0**。
故「调低 0.97」不会让闸2 开始工作，只是把门槛移进噪声区。真正在拦东西的只有
same_note_set 分支，所以**修它的输入**才是有效干预（本卡的做法）。

## 假守卫纪律（本文件是被这条纪律逼出来的）

首版写了 9 条纯函数断言，拿 HEAD 的旧代码回跑：**只有 2 条变红，7 条是假守卫**。
原因很实在 —— 取旧版时**只回滚了纯函数**（semantic_dedup.py），而调用方
（auto_combiner._load_semantic_context）里的「只装活 combo」**才是真 bug 所在**；
纯函数在测试里被直接喂进了全量查表，于是怎么测都绿。

⇒ 真正的守卫必须**打到调用方**：本文件用子进程 harness 直连 _load_semantic_context
与真实装配路径（见 B / C 段），并用旧代码实测过每条都红（见报告「假守卫验证」）。

## 装置注意（踩过的坑）

⚠️ _load_semantic_context 用 load_only(id, parent_ids, created_at) 取 Combo，
   **不含 is_active**。所以断言里**不许**在会话外用 c.is_active（会触发懒加载 ⇒
   MissingGreenlet）。要判活性一律走 SQL 取 id 集合。
"""

import os
import subprocess
import sys
import tempfile
import textwrap
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent))
from _subproc_harness import SENTINEL, assert_ok, bodyscript, finalize  # noqa: E402

BACKEND_ROOT = Path(__file__).resolve().parents[1]
PYTHON = sys.executable

# 纯函数侧（不需要库）直接用
sys.path.insert(0, str(BACKEND_ROOT))
from app.engine import semantic_dedup as sd  # noqa: E402


# ══════════════════════════════════════════════════════════════════════════════
# A. 纯函数：展开的**接口契约**（默认不设限、环安全、可显式封顶）
#    这三条只锁接口形状；真正的修法在调用方，见 B / C 段。
# ══════════════════════════════════════════════════════════════════════════════


class _Note:
    def __init__(self, nid, vec):
        self.id = nid
        self.embedding = vec


class _Combo:
    def __init__(self, cid, parent_ids, is_active=True, created_at=None):
        self.id = cid
        self.parent_ids = list(parent_ids)
        self.is_active = is_active
        self.created_at = created_at   # find_semantic_duplicate 会读它写证据


def _sim(pairs):
    return sd.build_note_similarity([_Note(k, v) for k, v in pairs.items()])


def test_expansion_is_exhaustive_beyond_depth_three():
    """展开默认**不设深度上限**：4 层链必须全部展开出来。

    （旧版 max_depth=3 ⇒ 丢掉最深的 note ⇒ 红。这是 2 条真红之一。）
    """
    sim = _sim({"a": [1.0, 0.0], "b": [1.0, 0.0], "c": [1.0, 0.0], "deep": [1.0, 0.0]})
    combos = {
        "C4": _Combo("C4", ["c", "deep"]),
        "C3": _Combo("C3", ["b", "C4"]),
        "C2": _Combo("C2", ["a", "C3"]),
        "C1": _Combo("C1", ["C2"]),
    }
    got = sd.combo_note_ids(["C1"], note_sim=sim, combos_by_id=combos)
    assert got == {"a", "b", "c", "deep"}, "链长 4 必须穷尽展开，实得 %s" % sorted(got)


def test_max_depth_default_is_unlimited_and_opt_in():
    """max_depth 必须**默认 None（不设限）**；显式启用时才封顶。

    （旧版默认 3 ⇒ 红。这是 2 条真红之二。）
    """
    import inspect

    for fn in (sd.combo_note_ids, sd.combo_centroid):
        assert inspect.signature(fn).parameters["max_depth"].default is None,             "%s 的 max_depth 默认必须是 None（不设限），否则会静默丢素材" % fn.__name__
    sim = _sim({"a": [1.0, 0.0]})
    combos = {"C2": _Combo("C2", ["a"]), "C1": _Combo("C1", ["C2"])}
    assert sd.combo_note_ids(["C1"], note_sim=sim, combos_by_id=combos, max_depth=1) == set()
    assert sd.combo_note_ids(["C1"], note_sim=sim, combos_by_id=combos) == {"a"}


def test_cycle_is_still_safe_and_terminates():
    """防环换成 seen 集合后，环形脏数据**仍必须终止**。

    ⚠️ 诚实标注：这条在旧代码上**也是绿的** —— 它是「不许因为改了防环手段而把安全性
    弄丢」的**回归护栏**，不是本卡的新增拦截力。
    """
    sim = _sim({"a": [1.0, 0.0]})
    combos = {"C1": _Combo("C1", ["C2", "a"]), "C2": _Combo("C2", ["C1"])}
    assert sd.combo_note_ids(["C1"], note_sim=sim, combos_by_id=combos) == {"a"}
    self_loop = {"S": _Combo("S", ["S", "a"])}
    assert sd.combo_note_ids(["S"], note_sim=sim, combos_by_id=self_loop) == {"a"}


# ══════════════════════════════════════════════════════════════════════════════
# B / C. **接线与行为**：打到调用方（真 bug 的所在地）
# ══════════════════════════════════════════════════════════════════════════════

HELPERS = '''
import json
from sqlalchemy import select
from app.database import async_session
from app.engine import auto_combiner
from app.engine import semantic_dedup as sd
from app.models.combo import Combo
from app.models.note import Note


async def seed_note(content, vec):
    async with async_session() as db:
        n = Note(content=content, embedding=vec, embedding_status="ready",
                 embedding_content_hash="h-" + content)
        db.add(n); await db.commit()
        return str(n.id)


async def seed_combo(content, parent_ids, *, is_active=True, level=1):
    async with async_session() as db:
        c = Combo(content=content, parent_ids=[str(p) for p in parent_ids],
                  is_active=is_active, value_score=0.9, combo_level=level)
        db.add(c); await db.commit()
        return str(c.id)


async def active_combo_ids():
    async with async_session() as db:
        rows = (await db.execute(select(Combo.id).where(Combo.is_active == True))).scalars().all()
    return {str(r) for r in rows}
'''

BODY_LOADER = '''
await init_db()
# 装配形状：活 combo LIVE 的 parent 是一个**已软删**的 combo DEAD，DEAD 藏着 note deep。
# 两个 note 取**不同**方向，质心才有可判别的形状：
#   全量查表下 LIVE 的向量 = mean(deep=(1,0), other=(0,1)) => 两分量相等
#   旧代码漏掉 dead 时只剩 other=(0,1) => 分量 (0,1)，明显不等 => 该断言在旧代码上必红
deep = await seed_note("deep-material", [1.0, 0.0])
other = await seed_note("live-material", [0.0, 1.0])
dead = await seed_combo("已经软删的旧产物", [deep], is_active=False)
live = await seed_combo("活着的产物", [other, dead], is_active=True)

async with async_session() as db:
    sib, lookup, note_sim = await auto_combiner._load_semantic_context(db)

# (1) 展开查表必须含**非活** combo —— 旧代码 where(is_active==True) 会漏掉 dead
assert dead in lookup, (
    "展开查表必须含非活 combo（旧版只装活 combo => 递归静默截断 => 素材塌陷 => 误伤）; "
    "lookup keys = %s" % sorted(lookup))
# (2) 被软删中间节点隔开的素材必须展开得出来，且集合精确
got = auto_combiner.combo_note_ids([live], note_sim=note_sim, combos_by_id=lookup)
assert deep in got, "被软删 combo 藏住的 note 必须被展开出来，实得 %s" % sorted(got)
assert got == {other, deep}, "展开必须精确，实得 %s" % sorted(got)
# (3) 质心同理：非活 parent 的向量也要参与
cen = auto_combiner.combo_centroid([live], note_sim=note_sim, combos_by_id=lookup)
assert cen is not None, "质心必须算得出"
assert abs(float(cen[0]) - float(cen[1])) < 1e-6, (
    "质心必须含非活 parent 的向量（mean(deep=(1,0), other=(0,1)) 两分量应相等；"
    "旧代码漏掉 dead 时只剩 (0,1)），实得 %s" % cen)
# (4) sibling 池仍只挂**活** combo（判重对手只能是活产物）—— 刻意的口径，别合并。
#     活性一律走 SQL 取 id 集合，**不许**读 ORM 的 c.is_active（load_only 没取它 ⇒ 懒加载崩）
live_ids = await active_combo_ids()
sib_ids = {str(c.id) for v in sib.values() for c in v}
assert sib_ids <= live_ids, "sibling 池里混进了非活 combo: %s" % sorted(sib_ids - live_ids)
assert live in sib_ids, "活产物本该进 sibling 索引"

print(SENTINEL)
'''

BODY_NO_FALSE_POSITIVE = '''
await init_db()
# 形态（live 库真实形态的缩小版）：两条 combo 直接 parent 不同、真素材也不同，
# 但双方各有一个**非活**中间 combo。
#   OLD 真素材 = {shared, p_only}，NEW 真素材 = {shared, q_only} —— 两者不同！
# 旧代码两边都截断成 {shared} => same_note_set 命中 => 误伤。
shared = await seed_note("shared-material", [1.0, 0.0])
p_only = await seed_note("p-only", [1.0, 0.0])
q_only = await seed_note("q-only", [0.0, 1.0])

p_dead = await seed_combo("旧的 P 中间产物", [p_only], is_active=False)
q_dead = await seed_combo("旧的 Q 中间产物", [q_only], is_active=False)
old = await seed_combo("OLD", [shared, p_dead], is_active=True)

async with async_session() as db:
    sib, lookup, note_sim = await auto_combiner._load_semantic_context(db)

new_parents = [shared, q_dead]
new_notes = auto_combiner.combo_note_ids(new_parents, note_sim=note_sim, combos_by_id=lookup)
cen = auto_combiner.combo_centroid(new_parents, note_sim=note_sim, combos_by_id=lookup)
old_notes = auto_combiner.combo_note_ids([shared, p_dead], note_sim=note_sim, combos_by_id=lookup)

assert old_notes == {shared, p_only}, "OLD 侧展开必须精确，实得 %s" % sorted(old_notes)
assert new_notes == {shared, q_only}, "NEW 侧展开必须精确，实得 %s" % sorted(new_notes)
assert old_notes != new_notes, "前置条件：两侧真素材必须不同（否则本用例无意义）"

pool = {}
for nid in new_notes:
    for s in sib.get(nid, ()):
        pool[str(s.id)] = s
dup, twin = sd.find_semantic_duplicate(
    [str(x) for x in new_parents], new_centroid=cen, new_note_ids=new_notes,
    siblings=pool.values(), note_sim=note_sim, combos_by_id=lookup,
)

assert dup is None, (
    "真素材不同（OLD={shared,p_only} vs NEW={shared,q_only}）=> 不许判重；"
    "却被判为与 %s 重复（same_note_set=%s）" % (
        twin, None if dup is None else dup.get("same_note_set")))

print(SENTINEL)
'''


def run_body(body: str) -> subprocess.CompletedProcess[str]:
    core = HELPERS + textwrap.dedent(body)
    script = (
        "import asyncio, sys\n"
        "sys.path.insert(0, r'%s')\n"
        "import app.models\n"
        "from app.database import init_db, engine\n"
        "SENTINEL = %r\n"
        "async def main():\n" % (BACKEND_ROOT, SENTINEL)
        + textwrap.indent(bodyscript(core, strict=True), "    ")
        + "\n    await engine.dispose()\nasyncio.run(main())\n"
    )
    with tempfile.TemporaryDirectory() as tmp:
        env = os.environ.copy()
        env["TRIDEA_DB_PATH"] = str(Path(tmp) / "dedup-expansion.db")
        env["PYTHONPATH"] = str(BACKEND_ROOT)
        env.pop("OPENAI_API_KEY", None)
        env.pop("TRIDEA_TOKEN", None)
        return subprocess.run([PYTHON, "-c", finalize(script)], cwd=BACKEND_ROOT,
                              env=env, text=True, capture_output=True, check=False)


def test_loader_uses_full_combo_table_for_expansion():
    """**本卡主守卫**：_load_semantic_context 的展开查表必须含非活 combo。

    旧代码在此必红（where is_active == True ⇒ dead 不在 lookup 里）。
    这是唯一能真正打到 bug 的层次 —— 纯函数怎么测都测不到调用方的装配口径。
    """
    assert_ok(run_body(BODY_LOADER), ctx="loader full-combo-table")


def test_no_false_positive_when_materials_differ():
    """**误伤守卫（本卡负向硬约束）**：真素材不同 ⇒ 不许判重。

    旧代码：查表漏掉非活中间节点 ⇒ 两侧都塌陷成 {shared} ⇒ same_note_set 命中 ⇒ 红。
    """
    assert_ok(run_body(BODY_NO_FALSE_POSITIVE), ctx="no-false-positive")
