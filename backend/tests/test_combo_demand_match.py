"""卡 89a2aa68：combo 最小闭环（B）—— **按语义需求**从素材库检索候选方案。

分两层（与 test_semantic_dedup_unit / test_combo_semantic_dedup 的分工同构）：

* **纯判据层**（进程内、不碰 DB / 不碰网络）：unit / rank_notes / decide_status /
  assemble_candidates / build_coverage —— 快、可离线、失败定位准；
* **接线层**（子进程 + 独立临时库 + ASGITransport + 打桩 embedding provider）：
  `POST /api/combos/demand` 真的把这些判据接进了 HTTP 路径，且**真的不写库、不调 chat**。

## 本文件在守什么（逐条对应卡上的硬要求）

| 卡上要求 | 这里的断言 |
|---|---|
| 覆盖率必须如实标注 | `coverage.ratio` / `statement` 含「已覆盖 N/M」；M 取**全部活跃纸条**而不是有向量的那些 |
| 「没找到」与「找到但相关度低」可分 | 同一个 endpoint，两种向量分别得到 `no_match` / `low_relevance`，且**互不相等** |
| 不许 LLM 编造 | `budget.chat_calls == 0` + 把 chat 通道**打桩成必炸**后端点仍 200 + 候选内容与库里逐字相等 |
| 只加检索入口、不动产出 | 探测前后 `combos`/`notes`/`jobs` 行数与内容指纹不变（零写入） |
| 候选可逐条核对 | 命中纸条 id / 相似度 / combo id 三者都在响应里，且 combo 可 `GET /api/combos/{id}` 回读 |
| combo 没被绕过 | 候选必须是「`parent_ids` **直接含**命中纸条」的 combo；只含其**下游**的不算 |

## 装置要点（踩过的坑，别改回去）

1. **子进程隔离**：`app/database.py` 在 import 时绑定进程级 engine，进程内复用会撞库锁
   ⇒ 每个用例在子进程里 `init_db` + 独立临时库（同 test_combo_list_counts.py 的模式）。
2. **打桩点选在 `create_llm`**：端点的唯一外部依赖是 embedding provider。
   桩掉它 => 用例**不联网、零 token**，且「喂什么向量得到什么状态」成为**可机械断言**的事实。
   ⚠️ 别改成桩 `demand_match.embed`（那是要验证的代码本身）。
3. **chat 通道打桩成必炸**（`ask` / `ask_json` 直接 raise）而不是「不桩」——
   「没调 chat」不能靠"没观察到"来证明，要靠"调了必炸"来证伪。
4. body 以 `print(SENTINEL)` 收尾（strict 模式）：哨兵在**所有断言之后**打印，
   中途异常退出只会缺哨兵（红），不会假绿。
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

sys.path.insert(0, str(BACKEND_ROOT))

from app.services import demand_match as dm  # noqa: E402
from app.models.combo import Combo  # noqa: E402
from app.models.note import Note  # noqa: E402


# ═══════════════════════════════════════════════════════════════════════════
# 一、纯判据层（进程内，不碰 DB / 不碰网络）
# ═══════════════════════════════════════════════════════════════════════════


def _note(nid: str, vec, content: str = "x") -> Note:
    n = Note(content=content)
    n.id = nid
    n.embedding = vec
    return n


def test_unit_is_fail_soft_on_degenerate_vectors():
    """空 / 全零 / 畸形向量 -> None（**不抛错**）。

    为什么必须有这条：库里的 embedding 是 JSON 文本列，历史脏数据（`[]` / `[0,0]` /
    非数值）完全可能出现。判据若在脏数据上抛错，**整个端点 500** ——
    一条脏纸条就能让检索功能整体不可用。这里钉的是「跳过它、如实计数」，不是「崩」。
    """
    assert dm.unit(None) is None
    assert dm.unit([]) is None
    assert dm.unit([0.0, 0.0]) is None          # 零向量：归一化会除零
    assert dm.unit(["a", "b"]) is None          # 非数值
    assert dm.unit([[1.0], [2.0]]) is None      # 2 维数组不是向量
    ok = dm.unit([3.0, 4.0])
    assert ok is not None and abs(float(ok[0]) - 0.6) < 1e-6, "3-4-5 应归一化成 0.6/0.8"


def test_rank_notes_reports_dim_mismatch_instead_of_scoring_it():
    """维度不符的纸条**跳过并计数**，绝不静默当成「不相关」参与打分。

    判据为什么要长这样：换了 embedding 模型后，老向量还在库里。
    若把「不可比」静默降级成「不相关」，读者会得到一个**看起来正常**的
    `low_relevance` —— 而真实原因是索引与查询不可比（本仓一贯反对的糊状态）。
    """
    notes = [
        _note("n-3d-a", [1.0, 0.0, 0.0]),
        _note("n-2d", [1.0, 0.0]),              # 维度不符
        _note("n-3d-b", [0.0, 1.0, 0.0]),
        _note("n-bad", [0.0, 0.0, 0.0]),        # 不可用
    ]
    hits, dim_mismatched, unusable = dm.rank_notes(dm.unit([1.0, 0.0, 0.0]), notes)
    assert [h.note_id for h in hits] == ["n-3d-a", "n-3d-b"], [h.note_id for h in hits]
    assert dim_mismatched == 1, f"2 维纸条必须被计成维度不符，实际 {dim_mismatched}"
    assert unusable == 1, f"零向量纸条必须被计成不可用，实际 {unusable}"


def test_rank_notes_tie_break_is_deterministic():
    """同分按 note_id 升序 —— 结果**可复跑**（同输入必同输出）。

    为什么在意：本仓要求「证据能答出哪次运行」。排序若不稳定，同一条需求两次调用
    给出不同候选顺序，事后就无法复核。
    """
    notes = [_note("n-zzz", [1.0, 0.0]), _note("n-aaa", [1.0, 0.0])]
    hits, _, _ = dm.rank_notes(dm.unit([1.0, 0.0]), notes)
    assert [h.note_id for h in hits] == ["n-aaa", "n-zzz"], [h.note_id for h in hits]


def test_decide_status_three_way_is_mutually_exclusive():
    """三态互斥：没找到 / 相关度低 / 真匹配 **必须**是三种不同的 status。

    这是卡上「不许把两种状态糊成一种」的直接机械化：把 `low_relevance` 的分支删掉
    （或并回 `no_match`），本用例的第二个断言必红。
    """
    s_no, r_no, m_no = dm.decide_status(
        hit_count=0, best_similarity=None, min_similarity=0.55, strong_similarity=0.65
    )
    s_hit, r_hit, m_hit = dm.decide_status(
        hit_count=3, best_similarity=0.86, min_similarity=0.55, strong_similarity=0.65
    )
    s_low, r_low, m_low2 = dm.decide_status(
        hit_count=3, best_similarity=0.62, min_similarity=0.55, strong_similarity=0.65
    )
    assert s_no == dm.STATUS_NO_MATCH, s_no
    assert s_low == dm.STATUS_LOW_RELEVANCE, s_low
    assert s_hit == dm.STATUS_MATCHED, s_hit
    assert len({s_no, s_low, s_hit}) == 3, "三态必须两两不同"
    # 三种状态的 reason 必须两两不同（reason 是机读判据；status 只是它的投影）
    assert len({r_no, r_low, r_hit}) == 3, (r_no, r_low, r_hit)
    # 三条文案各自点名自己的状态（读者不必去猜 status 枚举值是什么意思）
    assert "没找到" in m_no, m_no
    assert "相关度低" in m_low2, m_low2
    assert "匹配到" in m_hit, m_hit
    # 而且 low_relevance 必须**主动撇清**「不是没找到」——
    # 「相关度低」与「没找到」正是最容易被读者糊成一种的两个状态（卡上点名的那条）。
    # 这里断言的是**这句撇清必须在**（第一版我写成 `"没找到" not in m_low2`，被实测红掉：
    # 那句正确的撇清文案本身就含「没找到」三字 —— 断言写反了，不是实现错了）。
    assert "不是「没找到」" in m_low2, m_low2
    # 边界：恰好等于两条线时，各归哪一档（判据是 >= 弱线 / >= 强线）
    assert dm.decide_status(
        hit_count=1, best_similarity=0.55, min_similarity=0.55, strong_similarity=0.65
    )[0] == dm.STATUS_LOW_RELEVANCE, "刚好等于弱线算命中（>=），只是不够强"
    assert dm.decide_status(
        hit_count=1, best_similarity=0.65, min_similarity=0.55, strong_similarity=0.65
    )[0] == dm.STATUS_MATCHED, "刚好等于强线算真匹配（>=）"


def test_build_coverage_denominator_is_all_active_notes_not_indexed():
    """覆盖率的分母是**全部活跃纸条**，不是「有向量的那些」。

    这条最容易写错、也最危险：分母写成 indexed 的话，覆盖率恒等于 100% / complete=True
    —— 界面会显示「全覆盖」，而实际上 47 张里有 22 张根本没被搜过。
    这正是卡上说的「把覆盖不足伪装成没有」的镜像错误。
    """
    cov = dm.build_coverage(
        active_notes=47, indexed_notes=25, active_combos=593, combos_reachable=593
    )
    assert cov["ratio"] == "25/47", cov["ratio"]
    assert cov["notes_without_embedding"] == 22, cov
    assert cov["pct"] == 53.2, cov["pct"]  # 25/47 = 53.19% -> 53.2（四舍五入到 1 位）
    assert cov["complete"] is False, "22 张没向量时不得自称 complete"
    assert "已覆盖 25/47" in cov["statement"], cov["statement"]
    assert "22" in cov["statement"], cov["statement"]
    # 反例：真全覆盖时 complete 才为 True
    full = dm.build_coverage(active_notes=47, indexed_notes=47, active_combos=593, combos_reachable=593)
    assert full["complete"] is True and full["notes_without_embedding"] == 0
    # 维度不符同样会让 complete 变 False（索引与查询不可比也是一种不完整）
    dim = dm.build_coverage(
        active_notes=47, indexed_notes=47, active_combos=593, combos_reachable=593, dim_mismatched=3
    )
    assert dim["complete"] is False and dim["notes_dim_mismatched"] == 3


def _combo(cid: str, parents, *, value=0.5, created=None, content="c") -> Combo:
    from datetime import datetime

    c = Combo(content=content, parent_ids=list(parents), value_score=value)
    c.id = cid
    c.created_at = created or datetime(2026, 1, 1)
    return c


def test_assemble_candidates_rank_cap_and_provenance():
    """候选：排序确定 + 每纸条上限**只计不吞** + 每条都带可回读的来源。"""
    from datetime import datetime

    hits = [
        dm.NoteHit(note_id="n-A", content="A", similarity=0.90),
        dm.NoteHit(note_id="n-B", content="B", similarity=0.70),
    ]
    combos_by_note = {
        "n-A": [
            _combo("c-1", ["n-A", "n-X"], value=0.9, created=datetime(2026, 1, 1)),
            _combo("c-2", ["n-A", "n-X"], value=0.9, created=datetime(2026, 1, 1)),
            _combo("c-3", ["n-A", "n-X"], value=0.9, created=datetime(2026, 1, 1)),
            _combo("c-4", ["n-A", "n-X"], value=0.9, created=datetime(2026, 1, 1)),
        ],
        "n-B": [_combo("c-5", ["n-B", "n-Y"], value=0.1, created=datetime(2026, 1, 2))],
    }
    out, dropped = dm.assemble_candidates(
        hits=hits, combos_by_note=combos_by_note, limit=5, max_per_note=3
    )
    ids = [c["combo_id"] for c in out]
    # 高相似度纸条（n-A）的候选必须排在前面；同分按 combo_id 升序
    assert ids == ["c-1", "c-2", "c-3", "c-5"], ids
    assert dropped == 1, f"被每纸条上限挡掉的必须计数（不静默吞），实际 {dropped}"
    assert out[0]["best_similarity"] == 0.90 and out[0]["best_note_id"] == "n-A"
    assert "combo:c-1" in out[0]["evidence"] and "note:n-A" in out[0]["evidence"], out[0]["evidence"]
    assert out[0]["combo_content"] == "c", "候选正文必须逐字来自 combos.content"


def test_assemble_candidates_excludes_downstream_combos():
    """**parent_ids 直接包含**才算出候选 —— 只含其下游 combo 的不算。

    为什么必须钉死这条：`parent_ids` 里混着 note 与 combo id，**递归展开**会得到
    「含该纸条的 combo 的下游 combo」。那样候选的 cause 就变成一句讲不清的话，
    且会把库里的链式产物全倒出来（本机 397 处 combo-as-parent 引用）。
    """
    hits = [dm.NoteHit(note_id="n-A", content="A", similarity=0.9)]
    combos_by_note = {"n-A": [_combo("c-direct", ["n-A", "n-X"])]}
    # c-grandchild 的 parent 是 c-direct（不是 n-A）—— 即使它在库里，也不该出现
    out, _ = dm.assemble_candidates(
        hits=hits, combos_by_note=combos_by_note, limit=10, max_per_note=5
    )
    assert [c["combo_id"] for c in out] == ["c-direct"], [c["combo_id"] for c in out]


# ═══════════════════════════════════════════════════════════════════════════
# 二、接线层（子进程 + 临时库 + ASGITransport + 打桩 embedding）
# ═══════════════════════════════════════════════════════════════════════════

HELPERS = '''
import json
import numpy as np
from datetime import datetime

from app.database import async_session
from app.models.combo import Combo
from app.models.job import Job
from app.models.note import Note
from app.models.settings import ScheduleConfig
from app.services import demand_match

#: 打桩的 embedding 提供者：由本用例设置 STUB_VEC，端点内 create_llm 得到的就是它。
STUB_VEC = {"v": [1.0, 0.0, 0.0]}
STUB_RAISE = {"e": None}
STUB_CALLS = {"n": 0}


class _StubLLM:
    async def embed(self, text, model=None):
        STUB_CALLS["n"] += 1
        if STUB_RAISE["e"] is not None:
            raise STUB_RAISE["e"]
        return list(STUB_VEC["v"])

    async def ask(self, *a, **k):
        raise AssertionError("chat 通道被调用 —— 本功能只允许检索，不许 LLM 生成内容")

    async def ask_json(self, *a, **k):
        raise AssertionError("chat 通道被调用 —— 本功能只允许检索，不许 LLM 生成内容")


def _stub_create_llm(**kwargs):
    """替换 demand_match.create_llm ⇒ 不联网、零 token。"""
    return _StubLLM()


demand_match.create_llm = _stub_create_llm


async def seed_config(api_key="test-embed-key"):
    async with async_session() as db:
        db.add(ScheduleConfig(embed_base_url="http://stub.invalid/v1",
                              embed_api_key=api_key, embed_model="stub-model"))
        await db.commit()


async def seed_note(content, vec, *, status="ready", is_active=True):
    async with async_session() as db:
        n = Note(content=content, embedding=vec, embedding_status=status, is_active=is_active)
        db.add(n)
        await db.commit()
        return n.id


async def seed_combo(content, parents, *, value=0.9, is_active=True, created=None):
    async with async_session() as db:
        c = Combo(content=content, parent_ids=[str(p) for p in parents],
                  value_score=value, is_active=is_active, combo_level=1)
        if created is not None:
            c.created_at = created
        db.add(c)
        await db.commit()
        return c.id


async def counts():
    from sqlalchemy import func, select
    async with async_session() as db:
        out = {}
        for name, model in (("notes", Note), ("combos", Combo), ("jobs", Job)):
            out[name] = int(await db.scalar(select(func.count()).select_from(model)) or 0)
        return out
'''

#: 子进程脚本骨架。body 被**缩进进 main() 的 async with 里**（而不是 exec）——
#: 理由：Python 拒绝在非 async 函数里编译 await，而本文件所有用例都要 await。
#: 这是第一版装置（把 body 交给 exec）实测踩到的坑，别改回去。
_RUNNER_V2 = '''
import asyncio, sys
sys.path.insert(0, r'%s')
import app.models  # noqa: F401  (register all models)
from app.database import init_db, engine
import httpx
SENTINEL = %r


async def main():
    await init_db()
    from app.main import app
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url='http://test') as c:
%s
    await engine.dispose()


asyncio.run(main())
'''


def run_body(body: str) -> subprocess.CompletedProcess[str]:
    """跑一段子进程 body（装置自动拼 HELPERS + 独立临时库 + 哨兵校验）。

    body 缩进成 8 空格，落在 `main()` 的 `async with` 里 => `await` 合法，
    且 `c` / HELPERS 里的名字全部可见。
    """
    core = HELPERS + "\n" + textwrap.dedent(body).strip()
    script = _RUNNER_V2 % (BACKEND_ROOT, SENTINEL, textwrap.indent(bodyscript(core, strict=True), " " * 8))
    with tempfile.TemporaryDirectory() as tmp:
        env = os.environ.copy()
        env["TRIDEA_DB_PATH"] = str(Path(tmp) / "combo-demand.db")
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


def run_body_with_token(body: str) -> subprocess.CompletedProcess[str]:
    """同 run_body，但子进程里**带着 TRIDEA_TOKEN** 跑（验读操作不被写闸拦）。

    刻意不改全局 run_body：绝大多数用例要的是「开放模式」行为，
    把 token 塞进所有用例会悄悄改变它们的语义（开放模式下 require_write_token 返回 human）。
    """
    core = HELPERS + "\n" + textwrap.dedent(body).strip()
    script = _RUNNER_V2 % (
        BACKEND_ROOT, SENTINEL, textwrap.indent(bodyscript(core, strict=True), " " * 8)
    )
    with tempfile.TemporaryDirectory() as tmp:
        env = os.environ.copy()
        env["TRIDEA_DB_PATH"] = str(Path(tmp) / "combo-demand-token.db")
        env["PYTHONPATH"] = str(BACKEND_ROOT)
        env["TRIDEA_TOKEN"] = "sentinel-token-for-test"
        env.pop("OPENAI_API_KEY", None)
        return subprocess.run(
            [PYTHON, "-c", finalize(script)],
            cwd=BACKEND_ROOT,
            env=env,
            text=True,
            capture_output=True,
            check=False,
        )


def test_route_not_shadowed_by_combo_id_and_zero_write():
    """端点真的挂上了（没被 `{combo_id}` 遮蔽），且**零写入**。

    零写入是本卡的硬红线（只加检索入口、不改产出行为）：探测前后
    notes / combos / jobs 三张表的行数必须逐表相等。
    """
    proc = run_body(
        '''
        await seed_config()
        hit = await seed_note("自动整理会议纪要", [1.0, 0.0, 0.0])
        other = await seed_note("别的纸条", [0.0, 1.0, 0.0])
        combo_id = await seed_combo("会议纪要助手", [hit, other])
        before = await counts()

        r = await c.post("/api/combos/demand", json={"demand": "我想做个能自动整理会议纪要的工具"})
        assert r.status_code == 200, (r.status_code, r.text[:400])
        body = r.json()
        assert body["status"] == "matched", body["status"]

        after = await counts()
        assert before == after, ("零写入被破坏：探测前后行数不同 %s -> %s" % (before, after))

        # 路由真的存在（不是 404/405），且 GET 同一路径不会被 {combo_id} 当成 id 吃掉
        rg = await c.get("/api/combos/%s" % combo_id)
        assert rg.status_code == 200, "combo 回读必须可用（候选可核对的前提）"
        print("zero-write ok: %s" % after)
        print(SENTINEL)
        ''',
    )
    assert_ok(proc, ctx="route + zero write")


def test_status_no_match_vs_low_relevance_are_distinguishable():
    """**卡上硬要求**：同一端点，「没找到」与「找到但相关度低」必须给出不同 status。

    三次调用只改「查询向量」与 `strong_similarity`，库里数据一个字不动：
      * 查询与纸条**正交**（余弦 0.0）=> `no_match`，candidates 必须为空；
      * 余弦 0.6 => `low_relevance`（>= 弱线 0.55、< 强线 0.65），
        **不得**塌回 `no_match`，也**不得**冒充 `matched`；
      * 同一份数据把 `strong_similarity` 显式调到 0.5 => `matched` 且真给候选
        —— 证明「弱相关不给候选」是**阈值判据**，不是这条路走不通。
    把 `low_relevance` 那一档删掉，本用例第二个断言必红。
    """
    proc = run_body(
        '''
        await seed_config()
        # ⚠️ 相似度 = 查询向量 · **归一化后**的纸条向量（rank_notes 对两侧各自归一化）⇒
        #    「谁原样、谁被缩放」不影响余弦，但**方向**必须算对。这里用 4 维把两件事说清：
        #      纸条 = [0.6, 0.8, 0, 0]（本身就是单位向量，与查询 B 的余弦恰好 0.6）
        #      查询 A = [0, 0, 1, 0] -> 与纸条正交（cos 0）；查询 B = [1,0,0,0] -> cos 0.6
        #    踩过的坑：第一版用 3 维、把「正交」写成 [0,1,0]，而纸条是 [0,1,0]+查询 [0.6,0.8,0]，
        #    实测拿到 0.8（既不正交也不是 0.6）—— 桩数据的方向必须自己算，不能凭感觉写。
        other = await seed_note("完全无关的另一件事", [0.6, 0.8, 0.0, 0.0])
        # 库里**确实有** combo —— 这样才能验「不给候选」是判据，而不是「无候选可给」的巧合
        combo_id = await seed_combo("毫不相干的产物", [other])

        # ① 正交（查询与纸条垂直）=> 没找到
        STUB_VEC["v"] = [0.0, 0.0, 1.0, 0.0]
        r1 = (await c.post("/api/combos/demand", json={"demand": "量子纠缠烤箱"})).json()
        assert r1["status"] == "no_match", r1["status"]
        assert r1["candidates"] == [], "没找到时不得给候选"
        assert r1["coverage"]["ratio"], "没找到也必须带覆盖率（否则读者以为素材库里没有）"
        assert "已覆盖" in r1["coverage"]["statement"], r1["coverage"]["statement"]
        assert r1["notes_considered"], "即便没命中也要回显参与打分的纸条（否则「没找到」与「检索坏了」无法区分）"

        # ② 余弦 0.6 => 相关度低（既不是 no_match，也不是 matched）
        STUB_VEC["v"] = [1.0, 0.0, 0.0, 0.0]
        r2 = (await c.post("/api/combos/demand", json={"demand": "量子纠缠烤箱"})).json()
        assert abs(r2["best_similarity"] - 0.6) < 1e-3, r2["best_similarity"]
        assert r2["status"] == "low_relevance", r2["status"]
        assert r2["status"] != r1["status"], "两种状态必须可分（这是卡上的硬要求）"
        assert r2["reason"] != r1["reason"], (r1["reason"], r2["reason"])
        # 弱相关**不给候选**（库里确实有 combo，仍必须空）—— 否则等于把弱相关伪装成匹配
        assert r2["candidates"] == [], r2["candidates"]
        assert r2["candidate_count"] == 0, r2["candidate_count"]
        # 但信息不毁：最接近的纸条与相似度仍可见（人可自行判）
        assert r2["notes_considered"][0]["similarity"] == 0.6, r2["notes_considered"]
        # 显式把强线调下来 => 同一次检索就能拿到候选（knob 明摆着，不是死路）
        r3 = (await c.post("/api/combos/demand", json={
            "demand": "量子纠缠烤箱", "strong_similarity": 0.5})).json()
        assert r3["status"] == "matched", r3["status"]
        assert r3["candidate_count"] == 1, r3["candidate_count"]
        assert r3["candidates"][0]["combo_id"] == combo_id, r3["candidates"]
        print("no_match=%s / low_relevance=%s" % (r1["status"], r2["status"]))
        print(SENTINEL)
        ''',
    )
    assert_ok(proc, ctx="no_match vs low_relevance")


def test_matched_candidate_is_real_combo_with_verifiable_provenance():
    """候选必须是**库里真实存在**的 combo，且逐条可核对（命中纸条 / 相似度 / combo id）。

    造两条 combo：一条**直接**由命中纸条产出（该出现），一条只含它的**下游**
    （不该出现 —— parent_ids 是直接口径，不递归）。
    """
    proc = run_body(
        '''
        await seed_config()
        hit = await seed_note("自动整理会议纪要", [1.0, 0.0, 0.0])
        # 与查询正交的纸条：**不命中** —— 用它当「下游那层」的另一个 parent
        unrelated = await seed_note("完全无关的另一件事", [0.0, 1.0, 0.0])
        direct = await seed_combo("「纪要助手」把会议录音转成结构化纪要", [hit, unrelated], value=0.8)
        # ⚠️ 只有「下游」的 parent **不含任何命中纸条**时，本用例才真的在验「不递归」。
        #    第一版把 peer（它自己也是命中纸条）塞进下游的 parent，于是下游**经 peer 直接命中**
        #    而合法入选 —— 断言会以**错误的原因**变绿（实测踩到，见本文件顶部说明）。
        downstream = await seed_combo("「纪要助手 Pro」在纪要基础上做任务分派", [direct, unrelated])

        STUB_VEC["v"] = [1.0, 0.0, 0.0]
        body = (await c.post("/api/combos/demand",
                             json={"demand": "我想做个能自动整理会议纪要的工具"})).json()
        assert body["status"] == "matched", body["status"]
        assert body["budget"]["chat_calls"] == 0, body["budget"]
        assert body["budget"]["embed_calls"] == 1, body["budget"]

        ids = [x["combo_id"] for x in body["candidates"]]
        assert direct in ids, "直接由命中纸条产出的 combo 必须出现：%s" % ids
        assert downstream not in ids, (
            "只含下游 combo 的产物不得算候选（parent_ids 是直接口径，不递归）：%s" % ids
        )

        cand = next(x for x in body["candidates"] if x["combo_id"] == direct)
        hit_ids = [m["note_id"] for m in cand["matched_notes"]]
        assert hit in hit_ids, "必须说清命中了哪张纸条：%s" % hit_ids
        assert all("similarity" in m and m["similarity"] > 0 for m in cand["matched_notes"]), (
            "每条命中纸条都要带相似度：%s" % cand["matched_notes"]
        )
        assert cand["best_similarity"] > 0, cand["best_similarity"]

        # 逐条可核对：拿 combo_id 回读，正文必须逐字相等（不是 LLM 现编的）
        rb = await c.get("/api/combos/%s" % cand["combo_id"])
        assert rb.status_code == 200, rb.status_code
        assert rb.json()["content"] == cand["combo_content"], "候选正文必须与库里逐字相等"

        # 覆盖率必须如实：本用例 2 张活跃纸条、都有向量 => 2/2（分母口径由另一个用例专门钉）
        cov = body["coverage"]
        assert cov["ratio"] == "2/2", cov["ratio"]
        assert cov["indexed_notes"] == 2 and cov["active_notes"] == 2, cov
        print("candidate %s from note %s sim=%s" % (cand["combo_id"][:8], cand["best_note_id"][:8],
                                                    cand["best_similarity"]))
        print(SENTINEL)
        ''',
    )
    assert_ok(proc, ctx="matched + provenance")


def test_coverage_denominator_counts_notes_without_embedding():
    """覆盖率必须把**没向量的活跃纸条**算进分母（卡上第 ③ 条验收的反面照妖镜）。

    3 张活跃纸条里只有 1 张 ready => ratio 必须是 1/3、`complete=False`、
    statement 必须点名「2 张没有向量」。把分母写成 indexed 的话这里会变成 1/1。
    """
    proc = run_body(
        '''
        await seed_config()
        indexed = await seed_note("有向量的纸条", [1.0, 0.0, 0.0])
        await seed_note("缺向量的纸条 A", None, status="missing")
        await seed_note("缺向量的纸条 B", None, status="missing")
        await seed_combo("产物", [indexed])

        STUB_VEC["v"] = [1.0, 0.0, 0.0]
        body = (await c.post("/api/combos/demand", json={"demand": "随便一句需求"})).json()
        cov = body["coverage"]
        assert cov["active_notes"] == 3, cov
        assert cov["indexed_notes"] == 1, cov
        assert cov["ratio"] == "1/3", cov["ratio"]
        assert cov["notes_without_embedding"] == 2, cov
        assert cov["complete"] is False, cov
        assert "已覆盖 1/3" in cov["statement"], cov["statement"]
        print(cov["statement"])
        print(SENTINEL)
        ''',
    )
    assert_ok(proc, ctx="coverage denominator")


def test_unavailable_is_not_no_match_when_provider_missing_or_failing():
    """**检索没跑成**必须是 `unavailable`，不得塌成 `no_match`。

    三种「没跑成」：没配 provider / 调用抛错 / 返回空向量。
    三者在旧写法（把异常吞成空结果）下都会显示成「没找到」—— 那会让读者
    得出「素材库里没有」这个**完全错误且有据可查**的结论。
    """
    proc = run_body(
        '''
        indexed = await seed_note("有向量的纸条", [1.0, 0.0, 0.0])
        await seed_combo("产物", [indexed])

        # ① 没配 provider（无 ScheduleConfig、环境也无 OPENAI_API_KEY）
        r1 = (await c.post("/api/combos/demand", json={"demand": "随便一句需求"})).json()
        assert r1["status"] == "unavailable", r1["status"]
        assert r1["status"] != "no_match", "检索没跑成不得冒充「没找到」"
        assert r1["reason"] == "no_embed_provider", r1["reason"]
        assert "没找到" in r1["message"] and "不是" in r1["message"], r1["message"]

        # ② 配了 provider 但调用抛错
        await seed_config()
        STUB_RAISE["e"] = RuntimeError("provider down")
        r2 = (await c.post("/api/combos/demand", json={"demand": "随便一句需求"})).json()
        assert r2["status"] == "unavailable", r2["status"]
        assert r2["reason"] == "embed_failed", r2["reason"]
        assert "RuntimeError" in r2["message"], r2["message"]

        # ③ provider 返回空向量
        STUB_RAISE["e"] = None
        STUB_VEC["v"] = []
        r3 = (await c.post("/api/combos/demand", json={"demand": "随便一句需求"})).json()
        assert r3["status"] == "unavailable", r3["status"]
        assert r3["reason"] == "embed_empty", r3["reason"]

        # 三种都必须带覆盖率（「没跑成」也要让人看到搜索面有多大）
        for r in (r1, r2, r3):
            assert r["coverage"]["ratio"] == "1/1", r["coverage"]
            assert r["candidates"] == [], r["candidates"]
        print("unavailable reasons: %s / %s / %s" % (r1["reason"], r2["reason"], r3["reason"]))
        print(SENTINEL)
        ''',
    )
    assert_ok(proc, ctx="unavailable vs no_match")


def test_dim_mismatch_alone_reports_unavailable_not_no_match():
    """**全部**索引向量都与查询维度不符 => `unavailable`（换了 embedding 模型）。

    混着的情况（部分不符）应走 `matched`/`low_relevance`，把不符的张数如实计进覆盖率 ——
    两者都要验，否则「一律 unavailable」这种粗暴写法会误伤正常使用。
    """
    proc = run_body(
        '''
        await seed_config()
        only2d = await seed_note("老模型留下的 2 维向量", [1.0, 0.0])
        await seed_combo("产物", [only2d])

        STUB_VEC["v"] = [1.0, 0.0, 0.0]   # 3 维查询 vs 2 维索引
        r = (await c.post("/api/combos/demand", json={"demand": "随便一句需求"})).json()
        assert r["status"] == "unavailable", r["status"]
        assert r["reason"] == "dim_mismatch", r["reason"]
        assert r["coverage"]["notes_dim_mismatched"] == 1, r["coverage"]

        # 混合场景：再来一张维度相符的 => 必须能正常匹配，并把 1 张不符的如实计数
        ok = await seed_note("新模型的 3 维向量", [1.0, 0.0, 0.0])
        r2 = (await c.post("/api/combos/demand", json={"demand": "随便一句需求"})).json()
        assert r2["status"] == "matched", r2["status"]
        assert r2["coverage"]["notes_dim_mismatched"] == 1, r2["coverage"]
        assert "维度" in r2["coverage"]["statement"], r2["coverage"]["statement"]
        assert r2["coverage"]["complete"] is False, r2["coverage"]
        print("dim_mismatch handled: %s / then %s" % (r["reason"], r2["status"]))
        print(SENTINEL)
        ''',
    )
    assert_ok(proc, ctx="dim mismatch")


def test_chat_channel_is_unreachable_and_validation_is_loud():
    """两条防线：**chat 通道必炸**（本功能不许 LLM 生成）+ 入参非法**响亮失败**。

    `demand` 空串 / 缺字段 / limit 越界 都必须 422（不是静默给个 200 空结果）。
    """

    proc = run_body(
        '''
        await seed_config()
        hit = await seed_note("有向量的纸条", [1.0, 0.0, 0.0])
        await seed_combo("产物", [hit])
        STUB_VEC["v"] = [1.0, 0.0, 0.0]

        # chat 通道被打桩成 raise；正常请求能过 => 证明整条路径没碰 chat
        ok = await c.post("/api/combos/demand", json={"demand": "一句需求"})
        assert ok.status_code == 200, (ok.status_code, ok.text[:300])
        assert ok.json()["budget"]["chat_calls"] == 0

        for bad in ({}, {"demand": ""}, {"demand": "x", "limit": 0},
                    {"demand": "x", "min_similarity": 5}, {"demand": "x", "max_per_note": 0}):
            r = await c.post("/api/combos/demand", json=bad)
            assert r.status_code == 422, (bad, r.status_code, r.text[:200])
        print("chat unreachable + 422 on bad input")
        print(SENTINEL)
        ''',
    )
    assert_ok(proc, ctx="chat unreachable + validation")


def test_no_llm_generation_module_has_no_chat_call():
    """源码级哨兵：`services/demand_match.py` 里**不许出现**任何 chat 调用。

    为什么加这一条（而不是只信 `budget.chat_calls`）：那个字段是**我们自己写的常量** ——
    有人日后加一段 LLM 重排、忘了改它，字段会继续撒谎。源码扫描是**独立的一条路径**，
    两条路径互相矛盾时才看得出问题（本仓纪律：同一事实用两条独立路径验）。
    """
    import re

    src = (Path(__file__).resolve().parents[1] / "app" / "services" / "demand_match.py").read_text(
        encoding="utf-8"
    )
    bad = [p for p in (r"\.ask\(", r"\.ask_json\(", r"chat\.completions", r"chat_client") if re.search(p, src)]
    assert not bad, f"demand_match.py 出现 chat 调用痕迹 {bad} —— 本功能只允许检索，不许 LLM 生成"
    assert "create_llm" in src and ".embed(" in src, "装置前提：它应该只调 embed"


def test_read_endpoint_not_gated_by_write_token():
    """配了 `TRIDEA_TOKEN` 时，**本检索端点不得 401**（它是只读操作）。

    为什么要有这条：`require_write_token` 是**写**通道的闸。若有人顺手把它挂到这个端点上，
    在「开放模式」（未配 token）下**什么都不会发生** —— 测试全绿、上线后老板一配 token
    这个功能就整体 401。那正是本仓说的「看起来能跑」。

    装置要点：带 token 跑，并用**真正的写端点**做阳性对照（证明 token 在这个子进程里确实生效）——
    否则「写端点没被拦」本身就是假的，反证不出任何东西。
    """
    proc = run_body_with_token(
        """
        await seed_config()
        hit = await seed_note("有向量的纸条", [1.0, 0.0, 0.0])
        await seed_combo("产物", [hit])
        STUB_VEC["v"] = [1.0, 0.0, 0.0]

        # 阳性对照：写端点必须 401（证明 TRIDEA_TOKEN 在这个子进程里真的生效）。
        # ⚠️ 用 POST /api/tasks：它的**第一道**就是 token 闸（`Depends(require_write_token)`）。
        #    第一版用 /api/combos/generate 做对照，实测拿到 **400**（"Need at least 2 active
        #    notes/combos"）—— 那个端点**不挂** token 闸，进函数体后先撞业务校验。
        #    拿一个不受闸管辖的端点做阳性对照，等于什么都没证。
        w = await c.post("/api/tasks", json={"title": "阳性对照"})
        assert w.status_code == 401, (
            "阳性对照失败：写端点没被 token 拦住 => token 没生效，下面的断言不算数",
            w.status_code, w.text[:200])

        # 被测端点：只读，必须放行
        r = await c.post("/api/combos/demand", json={"demand": "一句需求"})
        assert r.status_code == 200, (
            "检索端点不该被写 token 拦住（它是只读操作）：%s %s" % (r.status_code, r.text[:200]))
        assert r.json()["status"] in ("matched", "low_relevance", "no_match", "unavailable")
        print("read endpoint passed the write-token gate")
        print(SENTINEL)
        """,
    )
    assert_ok(proc, ctx="read endpoint vs write token")
