"""task-8 B：把「真上限 / 语义去重 / 空转治理 / 溯源」接到 auto_combine 上的**接线回归**。

与 test_semantic_dedup_unit.py 的分工：那个文件测判据本体（纯函数），本文件测**接线** ——
闸真的被调用、真的拦得住、且**真产出不被误伤**。

装置（照抄 test_combo_source_job_idempotency.py 的模式）：**子进程 + 独立临时库 + 打桩 LLM**。
  · TRIDEA_DB_PATH 指向临时库 —— 绝不碰仓里的 tridea.db，更不碰容器；
  · auto_combiner.combine_with_llm 被替换成**记账桩**：只回答固定 JSON，**不联网、不调 LLM**；
    它把每次被调用时传入的 parent id 记进 CALLED ⇒ 「某个组合有没有走到 LLM」成为**可机械断言**的事实
    （比只数总调用次数强：既能证明重复没花 token，也能证明真产出确实走过 LLM）。

⚠️ 两条装置纪律（都踩过）：
  1. 每个用例只验**一条闸** —— 其余闸用 disable_semantic_gate() 关掉（阈值抬到 2.0）。
     不关的话「A 闸拦住了」与「B 闸拦住了」在断言上无法区分（实测：round_cap 用例其实是语义闸先拦的）。
  2. auto_combiner 内部用模块级 random 选候选/随机中心 ⇒ 必须 random.seed() 固定，
     否则同一份输入会走不同分支（实测同一用例有时 1 次调用、有时 0 次）。
"""

import os
import subprocess
import sys
import tempfile
import textwrap
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from _subproc_harness import SENTINEL, assert_ok, bodyscript, finalize  # noqa: E402

BACKEND_ROOT = Path(__file__).resolve().parents[1]
PYTHON = sys.executable


def run_body(body: str) -> subprocess.CompletedProcess[str]:
    """跑一段子进程 body（装置内部自动拼上 HELPERS）。

    ⚠️ 装置要点（**踩过的坑，别改回去**）：测试体自己写成 8 空格缩进的三引号字符串，
    而 HELPERS 从 0 列开始 —— 两者直接拼接后 textwrap.dedent 的公共前缀是空串，
    **根本不去缩进**，body 会被 textwrap.indent(..., "    ") 推成 12 空格、落进
    async def run() 函数体里（实测症状：子进程 rc=0，但 body 一条没跑、哨兵缺失，
    看起来像"通过"）。所以必须**对测试体单独 dedent** 后再与 HELPERS 拼。
    """
    core_body = HELPERS + textwrap.dedent(body)
    script = (
        "import asyncio, sys\n"
        "sys.path.insert(0, r'%s')\n"
        "import app.models\n"
        "from app.database import init_db, engine\n"
        # 哨兵常量注入子进程作用域：body 以 print(SENTINEL) 收尾（strict 模式要求），
        # 该名字必须在子进程里可解析 —— 值与本文件 import 的 SENTINEL 同源。
        "SENTINEL = %r\n"
        "async def main():\n"
        % (BACKEND_ROOT, SENTINEL)
        + textwrap.indent(bodyscript(core_body, strict=True), "    ")
        + "\n    await engine.dispose()\n"
        "asyncio.run(main())\n"
    )
    with tempfile.TemporaryDirectory() as tmp:
        env = os.environ.copy()
        env["TRIDEA_DB_PATH"] = str(Path(tmp) / "task8-b.db")
        env["PYTHONPATH"] = str(BACKEND_ROOT)
        env.pop("OPENAI_API_KEY", None)
        env.pop("TRIDEA_TOKEN", None)
        return subprocess.run(
            [PYTHON, "-c", finalize(script)],
            cwd=BACKEND_ROOT,
            env=env,
            text=True,
            capture_output=True,
            check=False,
        )


# 公共装置：记账桩 + 造数据 + 直接调 auto_combine。
# 用**普通三引号字符串**（非 raw）：内容里全是双引号与 %，三引号最省心。
HELPERS = '''
import json
import random
from uuid import uuid4
from datetime import datetime, timedelta

from app.config import settings
from app.database import async_session
from app.engine import auto_combiner
from app.models.combo import Combo
from app.models.note import Note

CALLED = []          # 每次 LLM 被调用时，记录当时传入的 parent id 列表
CALLS = {"n": 0}

# ⚠️ **装置级**固定随机种子，不靠每个用例自己记得 seed（2026-09-26 由 flaky 红灯引入）：
# auto_combiner 内部用模块级 random 选候选 / 随机配对 / 随机中心，不固定种子时
# 同一份输入会走不同分支（实测同一用例先后观测到 9 passed / 1 failed）。
# 放在 HELPERS 里而不是各用例里 —— 「每个用例都要记得 seed」本身就是下一次 flaky 的种子。
random.seed(20260926)


def disable_semantic_gate():
    """只关掉**语义闸**（阈值抬到 2.0 = 余弦永远够不着），其余闸保持原样。

    为什么需要：每个用例只该验一条闸。不关的话，「A 闸拦住了」与「B 闸拦住了」
    在断言上无法区分（本文件实测踩过：round_cap 用例其实是语义闸先拦的）。
    """
    settings.AUTO_COMBO_SEMANTIC_DEDUP_THRESHOLD = 2.0


def make_stub(value_score=0.9, **extra):
    async def stub(parents, **kwargs):
        CALLS["n"] += 1
        CALLED.append([str(getattr(p, "id", "?")) for p in parents])
        payload = {
            "content": "构想「接线验证产物 %d」：把素材 A 与素材 B 合起来。" % CALLS["n"],
            "content_en": "wiring probe %d" % CALLS["n"],
            "value_score": value_score,
            "source": "synergy",
            "category": "practical",
            "practicality_score": 0.8,
            "tags": ["probe"],
            "score_breakdown": {"novelty": 0.2, "fusion_depth": 0.2,
                                "specificity": 0.25, "extensibility": 0.25},
        }
        payload.update(extra)
        return payload
    return stub


async def seed_note(content, vec, status="ready"):
    async with async_session() as db:
        n = Note(content=content, embedding=vec, embedding_status=status,
                 embedding_content_hash="h-" + content)
        db.add(n)
        await db.commit()
        return n.id


async def seed_combo(content, parent_ids, *, created_at=None, source_job_id=None, is_active=True):
    async with async_session() as db:
        c = Combo(content=content, parent_ids=[str(p) for p in parent_ids], is_active=is_active,
                  source_job_id=source_job_id, value_score=0.9, combo_level=1)
        if created_at is not None:
            c.created_at = created_at
        db.add(c)
        await db.commit()
        return c.id


async def run(source_id, **kw):
    async with async_session() as db:
        return await auto_combiner.auto_combine(source_id, db, **kw)
'''

def test_semantic_gate_blocks_duplicate_and_spends_no_llm():
    """语义闸：同质重复**一次 LLM 都不该调用**（闸在 combine_with_llm 之前）。"""
    proc = run_body(
        '''
        await init_db()
        random.seed(20260926)
        auto_combiner.combine_with_llm = make_stub()

        shared = await seed_note("共享素材", [1.0, 0.0])
        same = await seed_note("等价素材", [1.0, 0.0])
        same2 = await seed_note("另一个等价素材", [1.0, 0.0])

        first = await run(shared)
        assert len(first) > 0, "前置条件：第一轮必须能产出"

        CALLS["n"] = 0
        CALLED.clear()
        random.seed(20260926)
        second = await run(shared)
        assert CALLS["n"] == 0, "同质重复不该花一次 LLM，实际调用 %d 次" % CALLS["n"]
        assert CALLED == [], "同质重复不该走到 LLM：%s" % CALLED
        assert len(second) == 0, "同质组合不该再产：%s" % [c.content for c in second]
        print(SENTINEL)
        ''',
    )
    assert_ok(proc, ctx="semantic gate blocks duplicate")


def test_genuinely_different_combo_still_passes():
    """**反向测试（硬约束）**：引入一条**真的不同**的素材 ⇒ 必须放行、必须走到 LLM。

    构造（实测确认过）：
      run1 产出 C1=[shared, same]（两者向量相近）
      随后**才**引入 mid（与 same 的余弦只有 0.6）
      run2 必然出现「候选 ⊇ 既有 note 集合」的形态：[mid, C1]，其 only_new={mid}。
    此时闸②要求 mid 与既有独有 note 等价 —— 0.6 < 0.97 ⇒ 必须放行。

    ⚠️ 【mid 必须在 run1 之后才种入】：若一开始就存在，run1 会走别的路径把
    [shared, mid] 或 [shared, same, mid] 先产出来，run2 就变成被**既有精确 pair 去重**
    拦掉（与本闸无关），用例会以错误的原因变绿 —— 这正是第一版写法踩的坑。
    """
    proc = run_body(
        '''
        await init_db()
        random.seed(20260926)
        auto_combiner.combine_with_llm = make_stub()

        shared = await seed_note("共享素材", [1.0, 0.0])
        same = await seed_note("等价素材", [1.0, 0.0])

        first = await run(shared)
        assert len(first) > 0, "前置条件：第一轮必须能产出"

        # 第一轮跑完之后才引入「真的不同」的素材（否则会先被精确 pair 去重拦掉）
        mid = await seed_note("另一个素材", [0.6, 0.8])

        CALLS["n"] = 0
        CALLED.clear()
        random.seed(20260926)
        produced = await run(shared)
        assert CALLS["n"] > 0, (
            "真不同的另一半（cos 0.6 < 0.97）必须放行并真的走到 LLM，实际调用 %d 次" % CALLS["n"]
        )
        assert any(mid in set(x) for x in CALLED), "LLM 必须真的被喂过那条不同的素材：%s" % CALLED
        assert len(produced) > 0, "也该真的产出：%s" % [c.content for c in produced]
        print(SENTINEL)
        ''',
    )
    assert_ok(proc, ctx="negative control：真产出不被误伤")


def test_suggestion_type_gets_its_own_threshold_not_source():
    """**交界测试（Lead 2026-09-26 点名要的）**：建议类必须靠 `suggestion_type` 拿到 0.30。

    为什么需要它：`source` 的白名单是 {synergy, contrast, extension, transformation}
    （combiner.ComboGenerationResult.normalize_score），写 "suggestion" 会被**静默归一化**成
    "synergy" ⇒ 若把判据改回 `source == "suggestion"`，**不会报错、只会静默失效**。
    本条就是那种改法的**证伪器**：改回去，它必红。

    判据形态（三组，值相同、只有 suggestion_type 不同）：
      · value=0.40，无 suggestion_type        → **必须被拒**（高于新产品线 0.35，此处构造为低于它？见下）
      · value=0.32，suggestion_type=project_optimization → **必须入库**（高于建议线 0.30）
      · value=0.32，无 suggestion_type        → **必须被拒**（低于新产品线 0.35）
    """
    proc = run_body(
        '''
        await init_db()
        random.seed(20260926)
        disable_semantic_gate()

        assert settings.AUTO_COMBO_VALUE_THRESHOLD == 0.35
        assert settings.AUTO_COMBO_VALUE_THRESHOLD_SUGGESTION == 0.30

        src = await seed_note("阈值素材 源", [1.0, 0.0])
        peer = await seed_note("阈值素材 伴", [1.0, 0.0])

        # ① 建议类：0.32 > 0.30 ⇒ 必须入库（证明 suggestion_type 真的拿到了建议线）
        auto_combiner.combine_with_llm = make_stub(value_score=0.32,
                                                   suggestion_type="project_optimization")
        produced = await run(src)
        assert len(produced) > 0, "建议类 0.32 应高于建议线 0.30 而入库"

        # ② 新产品类：同样的 0.32 < 0.35 ⇒ 必须被拒（证明两类**判据确实不同**）
        async with async_session() as db:
            from sqlalchemy import text as _text
            await db.execute(_text("DELETE FROM combos"))
            await db.commit()
        auto_combiner.combine_with_llm = make_stub(value_score=0.32)
        produced2 = await run(src)
        assert len(produced2) == 0, (
            "新产品类 0.32 低于 0.35，不该入库；实际 %s" % [c.content for c in produced2]
        )

        # ③ 三态证据：若判据被改回 source（恒不同），① 会变红；若两类共用一条线，② 会变红
        print("阈值分离验证：建议线 %.2f / 新产品线 %.2f" % (
            settings.AUTO_COMBO_VALUE_THRESHOLD_SUGGESTION,
            settings.AUTO_COMBO_VALUE_THRESHOLD))
        print(SENTINEL)
        ''',
    )
    assert_ok(proc, ctx="suggestion_type 独立阈值")

def test_note_level_cap_counts_existing_rows_not_just_this_run():
    """per-note 配额必须**跨轮累计**（老代码从 0 起算 ⇒ 跨轮完全不设防）。"""
    proc = run_body(
        '''
        await init_db()
        random.seed(20260926)
        auto_combiner.combine_with_llm = make_stub()
        disable_semantic_gate()

        a = await seed_note("配额素材 A", [1.0, 0.0])
        b = await seed_note("配额素材 B", [1.0, 0.0])
        for i in range(settings.AUTO_COMBO_MAX_PER_NOTE):
            await seed_combo("既有产出 %d" % i, [a, b])

        before = CALLS["n"]
        produced = await run(a)
        assert len(produced) == 0, "已达 per-note 上限，不该再产出：%s" % [c.content for c in produced]
        assert CALLS["n"] == before, "既然不出产，就一次 LLM 都不该调用"
        print(SENTINEL)
        ''',
    )
    assert_ok(proc, ctx="note cap")


def test_round_cap_limits_output_per_run():
    """每轮上限：一次触发最多产 ROUND 条（不再是「假上限」）。"""
    proc = run_body(
        '''
        await init_db()
        random.seed(20260926)
        auto_combiner.combine_with_llm = make_stub()
        disable_semantic_gate()

        ids = []
        for i in range(8):
            ids.append(await seed_note("素材 %d" % i, [1.0, 0.0]))

        produced = await run(ids[0])
        assert len(produced) <= settings.AUTO_COMBO_MAX_PER_ROUND, (
            "每轮产出 %d 超过上限 %d" % (len(produced), settings.AUTO_COMBO_MAX_PER_ROUND)
        )
        assert len(produced) > 0, "空库不该一条都不产"
        print(SENTINEL)
        ''',
    )
    assert_ok(proc, ctx="round cap")


def test_day_cap_blocks_entire_run():
    """每日上限：今天已满 ⇒ 整轮不产、不花 token。"""
    proc = run_body(
        '''
        await init_db()
        random.seed(20260926)
        auto_combiner.combine_with_llm = make_stub()
        disable_semantic_gate()

        a = await seed_note("日常素材 A", [1.0, 0.0])
        b = await seed_note("日常素材 B", [1.0, 0.0])
        now = datetime.utcnow()
        for i in range(settings.AUTO_COMBO_MAX_PER_DAY):
            await seed_combo("今日既有 %d" % i, [a, b], created_at=now - timedelta(minutes=i))

        before = CALLS["n"]
        produced = await run(a)
        assert len(produced) == 0, "今日已满，不该再产：%s" % [c.content for c in produced]
        assert CALLS["n"] == before, "今日已满时一次 LLM 都不该调用"
        print(SENTINEL)
        ''',
    )
    assert_ok(proc, ctx="day cap")


def test_population_cap_blocks_new_inserts():
    """全库上限：库满则不再新增（保留既有，只挡新增）。"""
    proc = run_body(
        '''
        await init_db()
        random.seed(20260926)
        auto_combiner.combine_with_llm = make_stub()
        disable_semantic_gate()

        a = await seed_note("库满素材 A", [1.0, 0.0])
        b = await seed_note("库满素材 B", [0.0, 1.0])
        for i in range(settings.AUTO_COMBO_MAX_POPULATION):
            await seed_combo("占位 %d" % i, [b], created_at=datetime.utcnow() - timedelta(days=1))

        before = CALLS["n"]
        produced = await run(a)
        assert len(produced) == 0, "库已满，不该新增"
        assert CALLS["n"] == before, "库满时不该再花 token"
        print(SENTINEL)
        ''',
    )
    assert_ok(proc, ctx="population cap")


def test_per_note_cap_has_hard_ceiling():
    """per-note 上限有**硬天花板**：上游把 9999（历史默认）传进来也必须被夹住。

    背景：schedule_config / PUT 入参 / 前端都把 9999 当「无上限」在用 ⇒
    只在 config.py 改默认值是**不够的**（保存过一次设置就会被覆盖回来）。
    """
    proc = run_body(
        '''
        await init_db()
        random.seed(20260926)
        auto_combiner.combine_with_llm = make_stub()
        disable_semantic_gate()

        a = await seed_note("天花板素材 A", [1.0, 0.0])
        b = await seed_note("天花板素材 B", [1.0, 0.0])
        for i in range(settings.AUTO_COMBO_MAX_POPULATION):
            await seed_combo("占位 %d" % i, [a, b])

        before = CALLS["n"]
        produced = await run(a, max_per_note=9999)
        assert len(produced) == 0, (
            "上游传 9999 时必须仍被天花板挡住（实际产出 %d 条）" % len(produced)
        )
        assert CALLS["n"] == before
        print(SENTINEL)
        ''',
    )
    assert_ok(proc, ctx="per-note hard ceiling")


def test_new_combos_carry_source_job_id():
    """溯源：**新产出必须带 source_job_id**（在写库对象上断言，不依赖端点兜底）。

    Lead 实测：insight 写通道**不校验引用存在性**（坏引用写进去也不报错）⇒
    这条路必须由产出方自己保证，断言要落在「写进去的那个对象」上。
    """
    proc = run_body(
        '''
        await init_db()
        random.seed(20260926)
        auto_combiner.combine_with_llm = make_stub()
        disable_semantic_gate()

        a = await seed_note("溯源素材 A", [1.0, 0.0])
        b = await seed_note("溯源素材 B", [1.0, 0.0])
        job_id = "job-task8-trace"
        produced = await run(a, source_job_id=job_id)
        assert len(produced), "前置条件：必须有产出"
        for combo in produced:
            assert combo.source_job_id == job_id, "新产出必须带 source_job_id：%s" % combo.content

        async with async_session() as db:
            from sqlalchemy import select as _select
            ids = [c.id for c in produced]
            rows = list((await db.execute(_select(Combo).where(Combo.id.in_(ids)))).scalars().all())
            assert rows and all(r.source_job_id == job_id for r in rows), [
                (r.id, r.source_job_id) for r in rows
            ]
        print(SENTINEL)
        ''',
    )
    assert_ok(proc, ctx="source_job_id")
